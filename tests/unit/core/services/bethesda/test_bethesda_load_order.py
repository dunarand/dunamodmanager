"""Unit tests for Bethesda load order discover, intra-mod MAST sorting, and profile overrides."""

from pathlib import Path
from unittest.mock import MagicMock

from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.services.bethesda.header_parser import (
    FLAG_MASTER,
    BethesdaHeaderParser,
)
from dunamodmanager.core.services.bethesda.plugins_txt_service import PluginsTxtSyncService
from tests.test_doubles import create_synthetic_bethesda_plugin
from tests.unit.core.test_bethesda_header_parser import _build_tes4_record


def _create_synthetic_bethesda_plugin(game_dir: Path, staging_dir: Path) -> BaseGamePlugin:
    """Create a synthetic Bethesda-strategy game plugin."""
    return create_synthetic_bethesda_plugin(
        game_dir,
        staging_dir,
        display_name="Test Bethesda Game",
    )


def test_intra_mod_mast_sort_preserves_dependency_over_alphabetical(tmp_path: Path) -> None:
    """Verify intra-mod MAST topological sort is preserved even when dependent .esp

    comes alphabetically before its master .esp within the same mod.
    """
    game_dir = tmp_path / "game"
    data_dir = game_dir / "Data"
    data_dir.mkdir(parents=True)

    staging_dir = tmp_path / "staging"
    staging_dir.mkdir(parents=True)

    plugin = _create_synthetic_bethesda_plugin(game_dir, staging_dir)

    # Base master in Data/
    (data_dir / "BaseMaster.esm").write_bytes(_build_tes4_record(flags=FLAG_MASTER))

    # Single mod with two regular .esp files:
    # A_Patch.esp depends on B_Core.esp via MAST
    # Alphabetically: A_Patch.esp < B_Core.esp
    mod_dir = staging_dir / "17095e14-2f30-5544-bef3-fdc1db8d92d0"
    mod_dir.mkdir(parents=True)
    (mod_dir / "A_Patch.esp").write_bytes(_build_tes4_record(flags=0, masters=["B_Core.esp"]))
    (mod_dir / "B_Core.esp").write_bytes(_build_tes4_record(flags=0, masters=["BaseMaster.esm"]))

    mock_db = MagicMock()
    mock_deploy_svc = MagicMock()
    mock_deploy_svc.get_ordered_mods.return_value = [
        {"mod_uid": "17095e14-2f30-5544-bef3-fdc1db8d92d0", "order_index": 1000, "tier": "BODY"}
    ]

    header_parser = BethesdaHeaderParser()
    sync_svc = PluginsTxtSyncService(
        db=mock_db, deploy_order_service=mock_deploy_svc, header_parser=header_parser
    )

    active_plugins = sync_svc.discover_active_plugins(plugin)
    names = [p["filename"] for p in active_plugins]

    # Base master first
    assert names[0] == "BaseMaster.esm"

    # Crucial assertion: B_Core.esp MUST appear BEFORE A_Patch.esp despite alphabetical order!
    idx_core = names.index("B_Core.esp")
    idx_patch = names.index("A_Patch.esp")
    assert idx_core < idx_patch

    # Also test sync_plugins_txt produces same correct order
    report = sync_svc.sync_plugins_txt(plugin)
    assert report.missing_masters == {}
    assert report.out_of_order_masters == {}

    plugins_txt = game_dir / "plugins.txt"
    lines = [
        line.lstrip("*").strip()
        for line in plugins_txt.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert lines.index("B_Core.esp") < lines.index("A_Patch.esp")


def test_reordering_managed_mods_updates_load_order_after_sync(tmp_path: Path) -> None:
    """Verify reordering managed mods in mod_deploy_order updates discover_active_plugins

    and sync_plugins_txt order even after plugin_load_order was populated by a previous sync.
    """
    game_dir = tmp_path / "game"
    data_dir = game_dir / "Data"
    data_dir.mkdir(parents=True)

    staging_dir = tmp_path / "staging"
    staging_dir.mkdir(parents=True)

    plugin = _create_synthetic_bethesda_plugin(game_dir, staging_dir)
    (data_dir / "BaseMaster.esm").write_bytes(_build_tes4_record(flags=FLAG_MASTER))

    # Mod 1 with Alpha.esp
    mod1_dir = staging_dir / "2083affc-e827-5049-84f5-f62d6af5638d"
    mod1_dir.mkdir(parents=True)
    (mod1_dir / "Alpha.esp").write_bytes(_build_tes4_record(flags=0))

    # Mod 2 with Beta.esp
    mod2_dir = staging_dir / "6edc24a9-c96f-5312-b38c-ac2ea002d118"
    mod2_dir.mkdir(parents=True)
    (mod2_dir / "Beta.esp").write_bytes(_build_tes4_record(flags=0))

    # Simulated in-memory plugin_load_order database table
    saved_plugin_load_orders: list[dict[str, object]] = []

    mock_db = MagicMock()
    mock_deploy_repo = MagicMock()

    def _set_plugin_load_orders(_domain, _prof_id, entries, *, replace=False):
        saved_plugin_load_orders.clear()
        for name, load_idx, en, mid, tier in entries:
            saved_plugin_load_orders.append(
                {
                    "plugin_name": name,
                    "load_index": load_idx,
                    "enabled": en,
                    "mod_uid": mid,
                    "tier": tier,
                }
            )

    def _get_plugin_load_orders(_domain, _prof_id):
        return saved_plugin_load_orders

    mock_deploy_repo.set_plugin_load_orders.side_effect = _set_plugin_load_orders
    mock_deploy_repo.get_plugin_load_orders.side_effect = _get_plugin_load_orders
    mock_db.deploy_order = mock_deploy_repo

    mock_deploy_svc = MagicMock()
    # Step 1: Initial mod deploy order has mod1 first, mod2 second
    mock_deploy_svc.get_ordered_mods.return_value = [
        {"mod_uid": "2083affc-e827-5049-84f5-f62d6af5638d", "order_index": 1000, "tier": "BODY"},
        {"mod_uid": "6edc24a9-c96f-5312-b38c-ac2ea002d118", "order_index": 2000, "tier": "BODY"},
    ]

    header_parser = BethesdaHeaderParser()
    sync_svc = PluginsTxtSyncService(
        db=mock_db, deploy_order_service=mock_deploy_svc, header_parser=header_parser
    )

    # Initial sync populates plugin_load_order (Alpha: 1, Beta: 2)
    sync_svc.sync_plugins_txt(plugin)
    assert len(saved_plugin_load_orders) == 3
    assert saved_plugin_load_orders[1]["plugin_name"] == "Alpha.esp"
    assert saved_plugin_load_orders[2]["plugin_name"] == "Beta.esp"

    # Step 2: User reorders mods in DeployOrderPane (mod2 now has order_index 500, mod1 has 1000)
    mock_deploy_svc.get_ordered_mods.return_value = [
        {"mod_uid": "6edc24a9-c96f-5312-b38c-ac2ea002d118", "order_index": 500, "tier": "BODY"},
        {"mod_uid": "2083affc-e827-5049-84f5-f62d6af5638d", "order_index": 1000, "tier": "BODY"},
    ]

    # Subsequent discover_active_plugins MUST reflect the new mod order
    # rather than frozen plugin_load_order!
    active_after = sync_svc.discover_active_plugins(plugin)
    names_after = [p["filename"] for p in active_after]
    assert names_after.index("Beta.esp") < names_after.index("Alpha.esp")

    # Resync writes updated order
    sync_svc.sync_plugins_txt(plugin)
    plugins_txt = game_dir / "plugins.txt"
    lines = [
        line.lstrip("*").strip()
        for line in plugins_txt.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert lines.index("Beta.esp") < lines.index("Alpha.esp")


def test_imported_multi_esp_cross_mod_interleaving_preserved(tmp_path: Path) -> None:
    """Verify LOOT-imported interleaving (ModA_Main.esp -> ModB.esp -> ModA_Patch.esp)

    is preserved in discover_active_plugins as long as mod_deploy_order is not inverted.
    """
    game_dir = tmp_path / "game"
    data_dir = game_dir / "Data"
    data_dir.mkdir(parents=True)

    staging_dir = tmp_path / "staging"
    staging_dir.mkdir(parents=True)

    plugin = _create_synthetic_bethesda_plugin(game_dir, staging_dir)
    (data_dir / "BaseMaster.esm").write_bytes(_build_tes4_record(flags=FLAG_MASTER))

    # Mod A ships both ModA_Main.esp and ModA_Patch.esp
    mod_a_dir = staging_dir / "2df141d1-4517-5148-8259-ba73a581f972"
    mod_a_dir.mkdir(parents=True)
    (mod_a_dir / "ModA_Main.esp").write_bytes(_build_tes4_record(flags=0))
    (mod_a_dir / "ModA_Patch.esp").write_bytes(
        _build_tes4_record(flags=0, masters=["ModA_Main.esp"])
    )

    # Mod B ships ModB.esp
    mod_b_dir = staging_dir / "c2408a40-9ab7-5be3-a727-eee836d96fe0"
    mod_b_dir.mkdir(parents=True)
    (mod_b_dir / "ModB.esp").write_bytes(_build_tes4_record(flags=0))

    saved_plugin_load_orders: list[dict[str, object]] = []
    saved_mod_orders: list[dict[str, object]] = [
        {"mod_uid": "2df141d1-4517-5148-8259-ba73a581f972", "order_index": 1000, "tier": "BODY"},
        {"mod_uid": "c2408a40-9ab7-5be3-a727-eee836d96fe0", "order_index": 2000, "tier": "BODY"},
    ]

    mock_db = MagicMock()
    mock_deploy_repo = MagicMock()

    def _set_plugin_load_orders(_domain, _prof_id, entries, *, replace=False):
        saved_plugin_load_orders.clear()
        for name, load_idx, en, mid, tier in entries:
            saved_plugin_load_orders.append(
                {
                    "plugin_name": name,
                    "load_index": load_idx,
                    "enabled": en,
                    "mod_uid": mid,
                    "tier": tier,
                }
            )

    def _get_plugin_load_orders(_domain, _prof_id):
        return saved_plugin_load_orders

    def _set_batch_mod_orders(_domain, _prof_id, orders):
        saved_mod_orders.clear()
        for mid, tier, _t_idx, o_idx in orders:
            saved_mod_orders.append({"mod_uid": mid, "order_index": o_idx, "tier": tier})

    def _persist_imported_plugin_orders(domain, profile, entries, orders, *, replace=False):
        _set_plugin_load_orders(domain, profile, entries, replace=replace)
        _set_batch_mod_orders(domain, profile, orders)

    mock_deploy_repo.persist_imported_plugin_orders.side_effect = _persist_imported_plugin_orders
    mock_deploy_repo.set_plugin_load_orders.side_effect = _set_plugin_load_orders
    mock_deploy_repo.get_plugin_load_orders.side_effect = _get_plugin_load_orders
    mock_deploy_repo.set_batch_mod_orders.side_effect = _set_batch_mod_orders
    mock_db.deploy_order = mock_deploy_repo

    mock_deploy_svc = MagicMock()
    mock_deploy_svc.get_ordered_mods.side_effect = lambda *_a, **_kw: list(saved_mod_orders)

    # Write external LOOT plugins.txt interleaving ModB.esp between ModA_Main.esp and ModA_Patch.esp
    (game_dir / "plugins.txt").write_text(
        "*BaseMaster.esm\r\n*ModA_Main.esp\r\n*ModB.esp\r\n*ModA_Patch.esp\r\n",
        encoding="utf-8",
    )

    sync_svc = PluginsTxtSyncService(db=mock_db, deploy_order_service=mock_deploy_svc)
    sync_svc.import_from_plugins_txt(plugin)

    active = sync_svc.discover_active_plugins(plugin)
    names = [p["filename"] for p in active]
    assert names == ["BaseMaster.esm", "ModA_Main.esp", "ModB.esp", "ModA_Patch.esp"]
