"""Integration tests for Bethesda activation state round-trip,

marker-only edit detection, empty list handling, legacy format, and atomicity.
"""

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.services.bethesda.header_parser import (
    FLAG_MASTER,
    BethesdaHeaderParser,
)
from dunamodmanager.core.services.bethesda.plugins_txt_service import PluginsTxtSyncService
from tests.test_doubles import create_bethesda_mod_uid as _create_mod_uid
from tests.test_doubles import create_synthetic_bethesda_plugin
from tests.unit.core.test_bethesda_header_parser import _build_tes4_record


def _create_synthetic_bethesda_plugin(
    game_dir: Path,
    staging_dir: Path,
    *,
    prefix_active_asterisk: bool = True,
    hardcoded_masters: list[str] | None = None,
) -> BaseGamePlugin:
    """Create a synthetic Bethesda game plugin with configurable asterisk and masters."""
    return create_synthetic_bethesda_plugin(
        game_dir,
        staging_dir,
        display_name="Synthetic Bethesda Game",
        prefix_active_asterisk=prefix_active_asterisk,
        hardcoded_masters=hardcoded_masters,
    )


def test_round_trip_active_and_inactive_plugins(tmp_path: Path, request) -> None:
    """Verify active and inactive entries round-trip without reactivation."""
    game_dir = tmp_path / "game"
    data_dir = game_dir / "Data"
    data_dir.mkdir(parents=True)
    staging_dir = tmp_path / "staging"
    staging_dir.mkdir(parents=True)

    db_path = tmp_path / "test.db"
    db = DatabaseManager(db_path)
    request.addfinalizer(db.close)

    plugin = _create_synthetic_bethesda_plugin(game_dir, staging_dir)
    (data_dir / "BaseMaster.esm").write_bytes(_build_tes4_record(flags=FLAG_MASTER))

    uid1 = _create_mod_uid(db, plugin.domain_name, 1001)
    uid2 = _create_mod_uid(db, plugin.domain_name, 1002)

    mod1_dir = staging_dir / uid1
    mod1_dir.mkdir()
    (mod1_dir / "ActiveMod.esp").write_bytes(_build_tes4_record(flags=0))

    mod2_dir = staging_dir / uid2
    mod2_dir.mkdir()
    (mod2_dir / "InactiveMod.esp").write_bytes(_build_tes4_record(flags=0))

    mock_deploy_svc = MagicMock()
    mock_deploy_svc.get_ordered_mods.return_value = [
        {"mod_uid": uid1, "order_index": 1000, "tier": "BODY"},
        {"mod_uid": uid2, "order_index": 2000, "tier": "BODY"},
    ]

    sync_svc = PluginsTxtSyncService(
        db=db, deploy_order_service=mock_deploy_svc, header_parser=BethesdaHeaderParser()
    )

    # 1. External tool writes plugins.txt with ActiveMod enabled and InactiveMod disabled
    plugins_txt = game_dir / "plugins.txt"
    plugins_txt.write_text(
        "*BaseMaster.esm\r\n*ActiveMod.esp\r\nInactiveMod.esp\r\n", encoding="utf-8"
    )

    # 2. Import into database
    count = sync_svc.import_from_plugins_txt(plugin)
    assert count == 3

    # Check database rows
    rows = db.deploy_order.get_plugin_load_orders(plugin.domain_name, "default")
    row_map = {str(r["plugin_name"]).lower(): dict(r) for r in rows}
    assert row_map["basemaster.esm"]["enabled"] == 1
    assert row_map["activemod.esp"]["enabled"] == 1
    assert row_map["inactivemod.esp"]["enabled"] == 0

    # 3. discover_active_plugins respects enabled flags
    discovered = sync_svc.discover_active_plugins(plugin)
    disc_map = {p["filename"].lower(): p for p in discovered}
    assert disc_map["basemaster.esm"]["enabled"] is True
    assert disc_map["activemod.esp"]["enabled"] is True
    assert disc_map["inactivemod.esp"]["enabled"] is False

    # 4. check_external_modification is False because disk matches DMM state
    assert sync_svc.check_external_modification(plugin) is False

    # 5. sync_plugins_txt round-trips without activating InactiveMod
    sync_svc.sync_plugins_txt(plugin)
    content = plugins_txt.read_text(encoding="utf-8")
    lines = [line.strip() for line in content.splitlines() if line.strip()]
    assert "*BaseMaster.esm" in lines
    assert "*ActiveMod.esp" in lines
    assert "InactiveMod.esp" in lines
    assert "*InactiveMod.esp" not in lines


def test_round_trip_omitted_plugins_remain_disabled(tmp_path: Path, request) -> None:
    """Verify omitted plugins are imported as disabled and not reactivated on sync."""
    game_dir = tmp_path / "game"
    data_dir = game_dir / "Data"
    data_dir.mkdir(parents=True)
    staging_dir = tmp_path / "staging"
    staging_dir.mkdir(parents=True)

    db_path = tmp_path / "test.db"
    db = DatabaseManager(db_path)
    request.addfinalizer(db.close)

    plugin = _create_synthetic_bethesda_plugin(game_dir, staging_dir)
    (data_dir / "BaseMaster.esm").write_bytes(_build_tes4_record(flags=FLAG_MASTER))

    uid1 = _create_mod_uid(db, plugin.domain_name, 1001)
    uid2 = _create_mod_uid(db, plugin.domain_name, 1002)

    mod1_dir = staging_dir / uid1
    mod1_dir.mkdir()
    (mod1_dir / "ActiveMod.esp").write_bytes(_build_tes4_record(flags=0))

    # OmittedMod is known in staging and Data, but absent from plugins.txt
    mod2_dir = staging_dir / uid2
    mod2_dir.mkdir()
    (mod2_dir / "OmittedMod.esp").write_bytes(_build_tes4_record(flags=0))

    mock_deploy_svc = MagicMock()
    mock_deploy_svc.get_ordered_mods.return_value = [
        {"mod_uid": uid1, "order_index": 1000, "tier": "BODY"},
        {"mod_uid": uid2, "order_index": 2000, "tier": "BODY"},
    ]

    sync_svc = PluginsTxtSyncService(
        db=db, deploy_order_service=mock_deploy_svc, header_parser=BethesdaHeaderParser()
    )

    # 1. External tool wrote plugins.txt omitting OmittedMod.esp
    plugins_txt = game_dir / "plugins.txt"
    plugins_txt.write_text("*BaseMaster.esm\r\n*ActiveMod.esp\r\n", encoding="utf-8")

    # 2. Import into database
    count = sync_svc.import_from_plugins_txt(plugin)
    assert count == 2

    # Check database: OmittedMod.esp recorded as disabled (enabled=0, tier=OMITTED)
    rows = db.deploy_order.get_plugin_load_orders(plugin.domain_name, "default")
    row_map = {str(r["plugin_name"]).lower(): dict(r) for r in rows}
    assert row_map["activemod.esp"]["enabled"] == 1
    assert row_map["omittedmod.esp"]["enabled"] == 0
    assert row_map["omittedmod.esp"]["tier"] == "OMITTED"

    # 3. discover_active_plugins sees OmittedMod as disabled and omitted
    discovered = sync_svc.discover_active_plugins(plugin)
    disc_map = {p["filename"].lower(): p for p in discovered}
    assert disc_map["activemod.esp"]["enabled"] is True
    assert disc_map["omittedmod.esp"]["enabled"] is False
    assert disc_map["omittedmod.esp"].get("is_omitted") is True

    # 4. sync_plugins_txt does NOT write OmittedMod.esp to plugins.txt
    sync_svc.sync_plugins_txt(plugin)
    content = plugins_txt.read_text(encoding="utf-8")
    lines = [line.strip() for line in content.splitlines() if line.strip()]
    assert "*BaseMaster.esm" in lines
    assert "*ActiveMod.esp" in lines
    assert "OmittedMod.esp" not in lines
    assert "*OmittedMod.esp" not in lines


def test_round_trip_empty_and_comment_only_plugins_txt(tmp_path: Path, request) -> None:
    """Verify empty and comment-only plugins.txt disable non-mandatory plugins without failing."""
    game_dir = tmp_path / "game"
    data_dir = game_dir / "Data"
    data_dir.mkdir(parents=True)
    staging_dir = tmp_path / "staging"
    staging_dir.mkdir(parents=True)

    db_path = tmp_path / "test.db"
    db = DatabaseManager(db_path)
    request.addfinalizer(db.close)

    plugin = _create_synthetic_bethesda_plugin(game_dir, staging_dir)
    (data_dir / "BaseMaster.esm").write_bytes(_build_tes4_record(flags=FLAG_MASTER))

    uid1 = _create_mod_uid(db, plugin.domain_name, 1001)

    mod1_dir = staging_dir / uid1
    mod1_dir.mkdir()
    (mod1_dir / "Mod1.esp").write_bytes(_build_tes4_record(flags=0))

    mock_deploy_svc = MagicMock()
    mock_deploy_svc.get_ordered_mods.return_value = [
        {"mod_uid": uid1, "order_index": 1000, "tier": "BODY"}
    ]

    sync_svc = PluginsTxtSyncService(
        db=db, deploy_order_service=mock_deploy_svc, header_parser=BethesdaHeaderParser()
    )

    plugins_txt = game_dir / "plugins.txt"

    # Case A: Comment-only file
    plugins_txt.write_text("# LOOT generated\r\n; User comment\r\n", encoding="utf-8")
    count = sync_svc.import_from_plugins_txt(plugin)
    assert count == 0

    rows = db.deploy_order.get_plugin_load_orders(plugin.domain_name, "default")
    row_map = {str(r["plugin_name"]).lower(): dict(r) for r in rows}
    # Mandatory master is preserved active
    assert row_map["basemaster.esm"]["enabled"] == 1
    # Ordinary mod is disabled
    assert row_map["mod1.esp"]["enabled"] == 0
    assert row_map["mod1.esp"]["tier"] == "OMITTED"

    # Sync writes only mandatory master
    sync_svc.sync_plugins_txt(plugin)
    content = plugins_txt.read_text(encoding="utf-8")
    lines = [line.strip() for line in content.splitlines() if line.strip()]
    assert lines == ["*BaseMaster.esm"]

    # Case B: Completely empty file
    plugins_txt.write_text("", encoding="utf-8")
    count_empty = sync_svc.import_from_plugins_txt(plugin)
    assert count_empty == 0

    sync_svc.sync_plugins_txt(plugin)
    lines_after_empty = [
        line.strip()
        for line in plugins_txt.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert lines_after_empty == ["*BaseMaster.esm"]


def test_read_failure_distinguished_from_empty(tmp_path: Path, request) -> None:
    """Verify missing file or read failure raises OSError rather than applying empty set."""
    game_dir = tmp_path / "game"
    data_dir = game_dir / "Data"
    data_dir.mkdir(parents=True)
    staging_dir = tmp_path / "staging"
    staging_dir.mkdir(parents=True)

    db_path = tmp_path / "test.db"
    db = DatabaseManager(db_path)
    request.addfinalizer(db.close)

    plugin = _create_synthetic_bethesda_plugin(game_dir, staging_dir)
    sync_svc = PluginsTxtSyncService(db=db)

    # plugins.txt does not exist
    plugins_txt = game_dir / "plugins.txt"
    assert not plugins_txt.exists()

    with pytest.raises(FileNotFoundError):
        sync_svc.import_from_plugins_txt(plugin)


def test_legacy_non_asterisk_format_round_trip(tmp_path: Path, request) -> None:
    """Verify legacy engines without asterisk prefix round-trip listed plugins."""
    game_dir = tmp_path / "game"
    data_dir = game_dir / "Data"
    data_dir.mkdir(parents=True)
    staging_dir = tmp_path / "staging"
    staging_dir.mkdir(parents=True)

    db_path = tmp_path / "test.db"
    db = DatabaseManager(db_path)
    request.addfinalizer(db.close)

    plugin = _create_synthetic_bethesda_plugin(game_dir, staging_dir, prefix_active_asterisk=False)
    (data_dir / "BaseMaster.esm").write_bytes(_build_tes4_record(flags=FLAG_MASTER))

    uid1 = _create_mod_uid(db, plugin.domain_name, 1001)
    uid2 = _create_mod_uid(db, plugin.domain_name, 1002)

    mod1_dir = staging_dir / uid1
    mod1_dir.mkdir()
    (mod1_dir / "LegacyOne.esp").write_bytes(_build_tes4_record(flags=0))

    mod2_dir = staging_dir / uid2
    mod2_dir.mkdir()
    (mod2_dir / "LegacyOmitted.esp").write_bytes(_build_tes4_record(flags=0))

    mock_deploy_svc = MagicMock()
    mock_deploy_svc.get_ordered_mods.return_value = [
        {"mod_uid": uid1, "order_index": 1000, "tier": "BODY"},
        {"mod_uid": uid2, "order_index": 2000, "tier": "BODY"},
    ]

    sync_svc = PluginsTxtSyncService(
        db=db, deploy_order_service=mock_deploy_svc, header_parser=BethesdaHeaderParser()
    )

    # Legacy plugins.txt: no asterisks; listed plugins are active
    plugins_txt = game_dir / "plugins.txt"
    plugins_txt.write_text("BaseMaster.esm\r\nLegacyOne.esp\r\n", encoding="utf-8")

    count = sync_svc.import_from_plugins_txt(plugin)
    assert count == 2

    rows = db.deploy_order.get_plugin_load_orders(plugin.domain_name, "default")
    row_map = {str(r["plugin_name"]).lower(): dict(r) for r in rows}
    assert row_map["basemaster.esm"]["enabled"] == 1
    assert row_map["legacyone.esp"]["enabled"] == 1
    assert row_map["legacyomitted.esp"]["enabled"] == 0

    sync_svc.sync_plugins_txt(plugin)
    content = plugins_txt.read_text(encoding="utf-8")
    lines = [line.strip() for line in content.splitlines() if line.strip()]
    assert lines == ["BaseMaster.esm", "LegacyOne.esp"]
    assert "LegacyOmitted.esp" not in lines
    assert "*" not in content


def test_marker_only_edits_detected(tmp_path: Path, request) -> None:
    """Verify check_external_modification detects marker-only edits (*Mod.esp <-> Mod.esp)."""
    game_dir = tmp_path / "game"
    data_dir = game_dir / "Data"
    data_dir.mkdir(parents=True)
    staging_dir = tmp_path / "staging"
    staging_dir.mkdir(parents=True)

    db_path = tmp_path / "test.db"
    db = DatabaseManager(db_path)
    request.addfinalizer(db.close)

    plugin = _create_synthetic_bethesda_plugin(game_dir, staging_dir)
    (data_dir / "BaseMaster.esm").write_bytes(_build_tes4_record(flags=FLAG_MASTER))

    uid1 = _create_mod_uid(db, plugin.domain_name, 1001)
    uid2 = _create_mod_uid(db, plugin.domain_name, 1002)

    mod1_dir = staging_dir / uid1
    mod1_dir.mkdir()
    (mod1_dir / "PluginA.esp").write_bytes(_build_tes4_record(flags=0))

    mod2_dir = staging_dir / uid2
    mod2_dir.mkdir()
    (mod2_dir / "PluginB.esp").write_bytes(_build_tes4_record(flags=0))

    mock_deploy_svc = MagicMock()
    mock_deploy_svc.get_ordered_mods.return_value = [
        {"mod_uid": uid1, "order_index": 1000, "tier": "BODY"},
        {"mod_uid": uid2, "order_index": 2000, "tier": "BODY"},
    ]

    sync_svc = PluginsTxtSyncService(
        db=db, deploy_order_service=mock_deploy_svc, header_parser=BethesdaHeaderParser()
    )

    plugins_txt = game_dir / "plugins.txt"
    plugins_txt.write_text("*BaseMaster.esm\r\n*PluginA.esp\r\nPluginB.esp\r\n", encoding="utf-8")

    sync_svc.import_from_plugins_txt(plugin)
    assert sync_svc.check_external_modification(plugin) is False

    # Marker-only edit 1: enable PluginB by adding asterisk (*PluginB.esp)
    plugins_txt.write_text("*BaseMaster.esm\r\n*PluginA.esp\r\n*PluginB.esp\r\n", encoding="utf-8")
    assert sync_svc.check_external_modification(plugin) is True

    # Marker-only edit 2: disable PluginA by removing asterisk (PluginA.esp)
    plugins_txt.write_text("*BaseMaster.esm\r\nPluginA.esp\r\nPluginB.esp\r\n", encoding="utf-8")
    assert sync_svc.check_external_modification(plugin) is True


def test_mandatory_masters_never_disabled(tmp_path: Path, request) -> None:
    """Verify engine-mandated masters remain active even if unasterisked in plugins.txt."""
    game_dir = tmp_path / "game"
    data_dir = game_dir / "Data"
    data_dir.mkdir(parents=True)
    staging_dir = tmp_path / "staging"
    staging_dir.mkdir(parents=True)

    db_path = tmp_path / "test.db"
    db = DatabaseManager(db_path)
    request.addfinalizer(db.close)

    plugin = _create_synthetic_bethesda_plugin(game_dir, staging_dir)
    (data_dir / "BaseMaster.esm").write_bytes(_build_tes4_record(flags=FLAG_MASTER))

    uid1 = _create_mod_uid(db, plugin.domain_name, 1001)

    mod1_dir = staging_dir / uid1
    mod1_dir.mkdir()
    (mod1_dir / "Regular.esp").write_bytes(_build_tes4_record(flags=0))

    mock_deploy_svc = MagicMock()
    mock_deploy_svc.get_ordered_mods.return_value = [
        {"mod_uid": uid1, "order_index": 1000, "tier": "BODY"}
    ]

    sync_svc = PluginsTxtSyncService(
        db=db, deploy_order_service=mock_deploy_svc, header_parser=BethesdaHeaderParser()
    )

    # plugins.txt lists BaseMaster.esm without asterisk
    plugins_txt = game_dir / "plugins.txt"
    plugins_txt.write_text("BaseMaster.esm\r\n*Regular.esp\r\n", encoding="utf-8")

    sync_svc.import_from_plugins_txt(plugin)
    rows = db.deploy_order.get_plugin_load_orders(plugin.domain_name, "default")
    row_map = {str(r["plugin_name"]).lower(): dict(r) for r in rows}
    # BaseMaster.esm MUST remain enabled=1 despite lack of '*' in modern format
    assert row_map["basemaster.esm"]["enabled"] == 1

    # Also test when BaseMaster.esm is completely omitted
    plugins_txt.write_text("*Regular.esp\r\n", encoding="utf-8")
    sync_svc.import_from_plugins_txt(plugin)
    rows_omitted = db.deploy_order.get_plugin_load_orders(plugin.domain_name, "default")
    row_map_omitted = {str(r["plugin_name"]).lower(): dict(r) for r in rows_omitted}
    assert row_map_omitted["basemaster.esm"]["enabled"] == 1


def test_atomic_persistence_no_partial_commit(tmp_path: Path, request) -> None:
    """Verify plugin_load_order and mod_deploy_order do not partially commit on failure."""
    game_dir = tmp_path / "game"
    data_dir = game_dir / "Data"
    data_dir.mkdir(parents=True)
    staging_dir = tmp_path / "staging"
    staging_dir.mkdir(parents=True)

    db_path = tmp_path / "test.db"
    db = DatabaseManager(db_path)
    request.addfinalizer(db.close)

    plugin = _create_synthetic_bethesda_plugin(game_dir, staging_dir)
    (data_dir / "BaseMaster.esm").write_bytes(_build_tes4_record(flags=FLAG_MASTER))

    uid1 = _create_mod_uid(db, plugin.domain_name, 1001)

    mod1_dir = staging_dir / uid1
    mod1_dir.mkdir()
    (mod1_dir / "ModA.esp").write_bytes(_build_tes4_record(flags=0))

    plugins_txt = game_dir / "plugins.txt"
    plugins_txt.write_text("*BaseMaster.esm\r\n*ModA.esp\r\n", encoding="utf-8")

    mock_deploy_svc = MagicMock()
    mock_deploy_svc.get_ordered_mods.return_value = [
        {"mod_uid": uid1, "order_index": 1000, "tier": "BODY"}
    ]

    sync_svc = PluginsTxtSyncService(
        db=db, deploy_order_service=mock_deploy_svc, header_parser=BethesdaHeaderParser()
    )

    # Initial successful import
    sync_svc.import_from_plugins_txt(plugin)
    initial_rows = db.deploy_order.get_plugin_load_orders(plugin.domain_name, "default")
    assert len(initial_rows) == 2

    # Now simulate a failure during parent mod order persistence within the atomic transaction
    orig_set_batch = db.deploy_order.set_batch_mod_orders

    def _failing_batch(*args, **kwargs):
        raise RuntimeError("Simulated database write failure during mod order commit")

    db.deploy_order.set_batch_mod_orders = _failing_batch

    plugins_txt.write_text("*BaseMaster.esm\r\n*ModA.esp\r\n*NewMod.esp\r\n", encoding="utf-8")

    with pytest.raises(RuntimeError, match="Simulated database write failure"):
        sync_svc.import_from_plugins_txt(plugin)

    # Transaction MUST have rolled back completely: NewMod.esp must NOT be in database!
    post_failure_rows = db.deploy_order.get_plugin_load_orders(plugin.domain_name, "default")
    post_map = {str(r["plugin_name"]).lower(): dict(r) for r in post_failure_rows}
    assert "newmod.esp" not in post_map
    assert len(post_failure_rows) == 2

    db.deploy_order.set_batch_mod_orders = orig_set_batch


def test_imported_multi_esp_cross_mod_interleaving_survives_sync(tmp_path: Path, request) -> None:
    """Verify imported per-plugin interleaving survives subsequent sync."""
    game_dir = tmp_path / "game"
    data_dir = game_dir / "Data"
    data_dir.mkdir(parents=True)
    staging_dir = tmp_path / "staging"
    staging_dir.mkdir(parents=True)

    db_path = tmp_path / "test.db"
    db = DatabaseManager(db_path)
    request.addfinalizer(db.close)

    plugin = _create_synthetic_bethesda_plugin(game_dir, staging_dir)
    (data_dir / "BaseMaster.esm").write_bytes(_build_tes4_record(flags=FLAG_MASTER))

    uid_a = _create_mod_uid(db, plugin.domain_name, 1001)
    uid_b = _create_mod_uid(db, plugin.domain_name, 1002)

    # Mod A ships both ModA_Main.esp and ModA_Patch.esp
    mod_a_dir = staging_dir / uid_a
    mod_a_dir.mkdir(parents=True)
    (mod_a_dir / "ModA_Main.esp").write_bytes(_build_tes4_record(flags=0))
    (mod_a_dir / "ModA_Patch.esp").write_bytes(
        _build_tes4_record(flags=0, masters=["ModA_Main.esp"])
    )

    # Mod B ships ModB.esp
    mod_b_dir = staging_dir / uid_b
    mod_b_dir.mkdir(parents=True)
    (mod_b_dir / "ModB.esp").write_bytes(_build_tes4_record(flags=0))

    mock_deploy_svc = MagicMock()
    mock_deploy_svc.get_ordered_mods.return_value = [
        {"mod_uid": uid_a, "order_index": 1000, "tier": "BODY"},
        {"mod_uid": uid_b, "order_index": 2000, "tier": "BODY"},
    ]

    sync_svc = PluginsTxtSyncService(
        db=db, deploy_order_service=mock_deploy_svc, header_parser=BethesdaHeaderParser()
    )

    # External LOOT interleaves ModB between ModA_Main and ModA_Patch
    plugins_txt = game_dir / "plugins.txt"
    plugins_txt.write_text(
        "*BaseMaster.esm\r\n*ModA_Main.esp\r\n*ModB.esp\r\n*ModA_Patch.esp\r\n",
        encoding="utf-8",
    )

    count = sync_svc.import_from_plugins_txt(plugin)
    assert count == 4

    # Verify discover_active_plugins preserves exact interleaving
    discovered = sync_svc.discover_active_plugins(plugin)
    names = [p["filename"] for p in discovered]
    assert names == ["BaseMaster.esm", "ModA_Main.esp", "ModB.esp", "ModA_Patch.esp"]

    # Subsequent sync writes back the exact interleaved order
    sync_svc.sync_plugins_txt(plugin)
    content = plugins_txt.read_text(encoding="utf-8")
    lines = [line.strip() for line in content.splitlines() if line.strip()]
    assert lines == ["*BaseMaster.esm", "*ModA_Main.esp", "*ModB.esp", "*ModA_Patch.esp"]
