"""Integration tests for Bethesda load order validation before publication and launch.

Validates complete active deployed plugin set:
- Disabled and missing master detection (distinguishing fatal missing from disabled).
- Cross-mod dependency misordering and cycle detection.
- Malformed header detection.
- Capability-model slot quotas (full, light, and synthetic medium plugins).
- File preservation on fatal validation failure.
- Pre-launch gate blocking launch on fatal validation errors.
- Valid cross-mod interleaving surviving publication and launch.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.models import (
    DeploymentManifest,
    DeploymentRecord,
)
from dunamodmanager.core.plugins.registry import plugin_registry
from dunamodmanager.core.services.bethesda.header_parser import (
    FLAG_MASTER,
    STARFIELD_HEADER_FORMAT,
    BethesdaHeaderParser,
)
from dunamodmanager.core.services.bethesda.models import (
    LoadOrderValidationError,
)
from dunamodmanager.core.services.bethesda.plugins_txt_service import PluginsTxtSyncService
from dunamodmanager.core.services.game_launcher_service import GameLauncherService
from tests.test_doubles import create_bethesda_mod_uid as _create_mod_uid
from tests.test_doubles import create_synthetic_bethesda_plugin
from tests.unit.core.test_bethesda_header_parser import _build_tes4_record


def _create_synthetic_bethesda_plugin(
    game_dir: Path,
    staging_dir: Path,
    *,
    domain_name: str = "test_bethesda_game",
    prefix_active_asterisk: bool = True,
    hardcoded_masters: list[str] | None = None,
    light_plugins_supported: bool = True,
    medium_plugins_supported: bool = False,
    full_plugin_limit: int = 254,
    light_plugin_limit: int = 4096,
    medium_plugin_limit: int = 256,
) -> BaseGamePlugin:
    """Create a synthetic Bethesda game plugin with configurable capabilities."""
    return create_synthetic_bethesda_plugin(
        game_dir,
        staging_dir,
        domain_name=domain_name,
        create_dummy_exe=True,
        prefix_active_asterisk=prefix_active_asterisk,
        hardcoded_masters=hardcoded_masters,
        light_plugins_supported=light_plugins_supported,
        medium_plugins_supported=medium_plugins_supported,
        full_plugin_limit=full_plugin_limit,
        light_plugin_limit=light_plugin_limit,
        medium_plugin_limit=medium_plugin_limit,
    )


def test_disabled_master_fatal_validation_preserves_files_and_blocks_launch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request,
) -> None:
    """Verify an enabled plugin requiring a disabled master raises fatal validation error,

    preserves on-disk plugins.txt, and blocks game launch.
    """
    game_dir = tmp_path / "game"
    data_dir = game_dir / "Data"
    data_dir.mkdir(parents=True)
    staging_dir = tmp_path / "staging"
    staging_dir.mkdir(parents=True)

    db_path = tmp_path / "test.db"
    db = DatabaseManager(db_path)
    request.addfinalizer(db.close)

    plugin = _create_synthetic_bethesda_plugin(game_dir, staging_dir)
    plugin_registry.register(plugin)

    # Base master
    (data_dir / "BaseMaster.esm").write_bytes(_build_tes4_record(flags=FLAG_MASTER))

    uid_parent = _create_mod_uid(db, plugin.domain_name, 2001)
    uid_child = _create_mod_uid(db, plugin.domain_name, 2002)

    # Parent.esm (disabled in mod status/profile)
    parent_dir = staging_dir / uid_parent
    parent_dir.mkdir()
    (parent_dir / "Parent.esm").write_bytes(
        _build_tes4_record(flags=FLAG_MASTER, masters=["BaseMaster.esm"])
    )

    # Child.esp (enabled, depends on Parent.esm)
    child_dir = staging_dir / uid_child
    child_dir.mkdir()
    (child_dir / "Child.esp").write_bytes(_build_tes4_record(flags=0, masters=["Parent.esm"]))

    # Pre-populate plugins.txt with existing good state
    plugins_txt = game_dir / "plugins.txt"
    original_content = "*BaseMaster.esm\r\n"
    plugins_txt.write_text(original_content, encoding="utf-8")

    mock_deploy_svc = MagicMock()
    # Parent mod is DISABLED, Child mod is ENABLED
    mock_deploy_svc.get_ordered_mods.return_value = [
        {"mod_uid": uid_parent, "order_index": 1000, "tier": "BODY", "enabled": False},
        {"mod_uid": uid_child, "order_index": 2000, "tier": "BODY", "enabled": True},
    ]
    # Enabled staging dirs only returns Child mod
    mock_deploy_svc.get_enabled_staging_dirs.side_effect = lambda _d, mid, _p, **_kw: (
        [child_dir] if mid == uid_child else []
    )

    sync_svc = PluginsTxtSyncService(
        db=db, deploy_order_service=mock_deploy_svc, header_parser=BethesdaHeaderParser()
    )

    # 1. Validate load order
    report = sync_svc.validate_load_order(plugin)
    assert report.has_fatal_errors is True
    assert report.is_valid is False
    assert "Child.esp" in report.disabled_masters
    assert "Parent.esm" in report.disabled_masters["Child.esp"]
    assert report.missing_masters == {}

    # 2. sync_plugins_txt must raise LoadOrderValidationError and preserve on-disk files
    with pytest.raises(LoadOrderValidationError) as exc_info:
        sync_svc.sync_plugins_txt(plugin)
    assert "Parent.esm" in str(exc_info.value)
    assert exc_info.value.report == report
    # Critical: plugins.txt MUST be preserved unchanged!
    assert plugins_txt.read_bytes() == original_content.encode("utf-8")

    # 3. Game launch must abort without launching the executable
    launcher_service = GameLauncherService(db=db)
    monkeypatch.setattr(
        "dunamodmanager.core.services.bethesda.plugins_txt_service.PluginsTxtSyncService",
        lambda *_a, **_kw: sync_svc,
    )
    monkeypatch.setattr(
        launcher_service,
        "_launch_executable",
        MagicMock(side_effect=AssertionError("Should not be called!")),
    )

    with pytest.raises(LoadOrderValidationError):
        launcher_service.launch_game(plugin.domain_name, db=db)

    # 4. Explicit override: ignore_validation_errors=True allows launch
    mock_launch_exec = MagicMock()
    monkeypatch.setattr(launcher_service, "_launch_executable", mock_launch_exec)
    launcher_service.launch_game(plugin.domain_name, db=db, ignore_validation_errors=True)
    assert mock_launch_exec.called


def test_missing_master_fatal_validation_preserves_files_and_blocks_launch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request,
) -> None:
    """Verify an enabled plugin requiring a non-existent master raises fatal validation error,

    preserves on-disk files, and blocks launch.
    """
    game_dir = tmp_path / "game"
    data_dir = game_dir / "Data"
    data_dir.mkdir(parents=True)
    staging_dir = tmp_path / "staging"
    staging_dir.mkdir(parents=True)

    db_path = tmp_path / "test.db"
    db = DatabaseManager(db_path)
    request.addfinalizer(db.close)

    plugin = _create_synthetic_bethesda_plugin(game_dir, staging_dir)
    plugin_registry.register(plugin)

    (data_dir / "BaseMaster.esm").write_bytes(_build_tes4_record(flags=FLAG_MASTER))

    uid_broken = _create_mod_uid(db, plugin.domain_name, 2003)
    mod_dir = staging_dir / uid_broken
    mod_dir.mkdir()
    (mod_dir / "BrokenMod.esp").write_bytes(
        _build_tes4_record(flags=0, masters=["NonExistentMaster.esm"])
    )

    plugins_txt = game_dir / "plugins.txt"
    original_content = "*BaseMaster.esm\r\n"
    plugins_txt.write_text(original_content, encoding="utf-8")

    mock_deploy_svc = MagicMock()
    mock_deploy_svc.get_ordered_mods.return_value = [
        {"mod_uid": uid_broken, "order_index": 1000, "tier": "BODY", "enabled": True}
    ]
    mock_deploy_svc.get_enabled_staging_dirs.return_value = [mod_dir]

    sync_svc = PluginsTxtSyncService(
        db=db, deploy_order_service=mock_deploy_svc, header_parser=BethesdaHeaderParser()
    )

    report = sync_svc.validate_load_order(plugin)
    assert report.has_fatal_errors is True
    assert "BrokenMod.esp" in report.missing_masters
    assert "NonExistentMaster.esm" in report.missing_masters["BrokenMod.esp"]

    # sync_plugins_txt rejects and preserves output
    with pytest.raises(LoadOrderValidationError):
        sync_svc.sync_plugins_txt(plugin)
    assert plugins_txt.read_bytes() == original_content.encode("utf-8")

    # launch_game rejects
    launcher_service = GameLauncherService(db=db)
    monkeypatch.setattr(
        "dunamodmanager.core.services.bethesda.plugins_txt_service.PluginsTxtSyncService",
        lambda *_a, **_kw: sync_svc,
    )
    monkeypatch.setattr(
        launcher_service,
        "_launch_executable",
        MagicMock(side_effect=AssertionError("Should not launch!")),
    )
    with pytest.raises(LoadOrderValidationError):
        launcher_service.launch_game(plugin.domain_name, db=db)


def test_cross_mod_misordering_out_of_order_masters_blocks_launch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request,
) -> None:
    """Verify cross-mod master misordering is detected across the full active set

    and blocks publication and launch.
    """
    game_dir = tmp_path / "game"
    data_dir = game_dir / "Data"
    data_dir.mkdir(parents=True)
    staging_dir = tmp_path / "staging"
    staging_dir.mkdir(parents=True)

    db_path = tmp_path / "test.db"
    db = DatabaseManager(db_path)
    request.addfinalizer(db.close)

    plugin = _create_synthetic_bethesda_plugin(game_dir, staging_dir)
    plugin_registry.register(plugin)

    (data_dir / "BaseMaster.esm").write_bytes(_build_tes4_record(flags=FLAG_MASTER))

    uid_child = _create_mod_uid(db, plugin.domain_name, 2004)
    uid_parent = _create_mod_uid(db, plugin.domain_name, 2005)

    # Mod A has Child.esp (requires Parent.esp)
    mod_a_dir = staging_dir / uid_child
    mod_a_dir.mkdir()
    (mod_a_dir / "Child.esp").write_bytes(_build_tes4_record(flags=0, masters=["Parent.esp"]))

    # Mod B has Parent.esp
    mod_b_dir = staging_dir / uid_parent
    mod_b_dir.mkdir()
    (mod_b_dir / "Parent.esp").write_bytes(_build_tes4_record(flags=0, masters=["BaseMaster.esm"]))

    plugins_txt = game_dir / "plugins.txt"
    original_content = "*BaseMaster.esm\r\n"
    plugins_txt.write_text(original_content, encoding="utf-8")

    # Mod A is ordered BEFORE Mod B (1000 < 2000), placing Child.esp before Parent.esp!
    mock_deploy_svc = MagicMock()
    mock_deploy_svc.get_ordered_mods.return_value = [
        {"mod_uid": uid_child, "order_index": 1000, "tier": "BODY", "enabled": True},
        {"mod_uid": uid_parent, "order_index": 2000, "tier": "BODY", "enabled": True},
    ]
    mock_deploy_svc.get_enabled_staging_dirs.side_effect = lambda _d, mid, _p, **_kw: (
        [mod_a_dir] if mid == uid_child else [mod_b_dir]
    )

    sync_svc = PluginsTxtSyncService(
        db=db, deploy_order_service=mock_deploy_svc, header_parser=BethesdaHeaderParser()
    )

    report = sync_svc.validate_load_order(plugin)
    assert report.has_fatal_errors is True
    assert "Child.esp" in report.out_of_order_masters
    assert "Parent.esp" in report.out_of_order_masters["Child.esp"]

    # Blocked sync preserves file
    with pytest.raises(LoadOrderValidationError):
        sync_svc.sync_plugins_txt(plugin)
    assert plugins_txt.read_bytes() == original_content.encode("utf-8")

    # Blocked launch
    launcher = GameLauncherService(db=db)
    monkeypatch.setattr(
        "dunamodmanager.core.services.bethesda.plugins_txt_service.PluginsTxtSyncService",
        lambda *_a, **_kw: sync_svc,
    )
    monkeypatch.setattr(launcher, "_launch_executable", MagicMock(side_effect=AssertionError()))
    with pytest.raises(LoadOrderValidationError):
        launcher.launch_game(plugin.domain_name, db=db)


def test_dependency_cycles_detected_and_blocks_launch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request,
) -> None:
    """Verify circular dependencies (A -> B -> A) are detected and block sync and launch."""
    game_dir = tmp_path / "game"
    data_dir = game_dir / "Data"
    data_dir.mkdir(parents=True)
    staging_dir = tmp_path / "staging"
    staging_dir.mkdir(parents=True)

    db_path = tmp_path / "test.db"
    db = DatabaseManager(db_path)
    request.addfinalizer(db.close)

    plugin = _create_synthetic_bethesda_plugin(game_dir, staging_dir)
    plugin_registry.register(plugin)

    (data_dir / "BaseMaster.esm").write_bytes(_build_tes4_record(flags=FLAG_MASTER))

    uid_a = _create_mod_uid(db, plugin.domain_name, 2006)
    uid_b = _create_mod_uid(db, plugin.domain_name, 2007)

    # Mod A requires Mod B
    mod_a_dir = staging_dir / uid_a
    mod_a_dir.mkdir()
    (mod_a_dir / "ModA.esp").write_bytes(_build_tes4_record(flags=0, masters=["ModB.esp"]))

    # Mod B requires Mod A
    mod_b_dir = staging_dir / uid_b
    mod_b_dir.mkdir()
    (mod_b_dir / "ModB.esp").write_bytes(_build_tes4_record(flags=0, masters=["ModA.esp"]))

    plugins_txt = game_dir / "plugins.txt"
    original_content = "*BaseMaster.esm\r\n"
    plugins_txt.write_text(original_content, encoding="utf-8")

    mock_deploy_svc = MagicMock()
    mock_deploy_svc.get_ordered_mods.return_value = [
        {"mod_uid": uid_a, "order_index": 1000, "tier": "BODY", "enabled": True},
        {"mod_uid": uid_b, "order_index": 2000, "tier": "BODY", "enabled": True},
    ]
    mock_deploy_svc.get_enabled_staging_dirs.side_effect = lambda _d, mid, _p, **_kw: (
        [mod_a_dir] if mid == uid_a else [mod_b_dir]
    )

    sync_svc = PluginsTxtSyncService(
        db=db, deploy_order_service=mock_deploy_svc, header_parser=BethesdaHeaderParser()
    )

    report = sync_svc.validate_load_order(plugin)
    assert report.has_fatal_errors is True
    assert len(report.cycles) > 0
    cycle = report.cycles[0]
    assert "ModA.esp" in cycle and "ModB.esp" in cycle

    with pytest.raises(LoadOrderValidationError) as exc_info:
        sync_svc.sync_plugins_txt(plugin)
    assert "Dependency cycle detected" in str(exc_info.value)
    assert plugins_txt.read_bytes() == original_content.encode("utf-8")

    launcher = GameLauncherService(db=db)
    monkeypatch.setattr(
        "dunamodmanager.core.services.bethesda.plugins_txt_service.PluginsTxtSyncService",
        lambda *_a, **_kw: sync_svc,
    )
    monkeypatch.setattr(launcher, "_launch_executable", MagicMock(side_effect=AssertionError()))
    with pytest.raises(LoadOrderValidationError):
        launcher.launch_game(plugin.domain_name, db=db)


def test_malformed_headers_detected_and_blocks_launch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request,
) -> None:
    """Verify corrupt plugin files (< 20 bytes or bad magic) are detected as malformed headers."""
    game_dir = tmp_path / "game"
    data_dir = game_dir / "Data"
    data_dir.mkdir(parents=True)
    staging_dir = tmp_path / "staging"
    staging_dir.mkdir(parents=True)

    db_path = tmp_path / "test.db"
    db = DatabaseManager(db_path)
    request.addfinalizer(db.close)

    plugin = _create_synthetic_bethesda_plugin(game_dir, staging_dir)
    plugin_registry.register(plugin)

    (data_dir / "BaseMaster.esm").write_bytes(_build_tes4_record(flags=FLAG_MASTER))

    uid_corrupt = _create_mod_uid(db, plugin.domain_name, 2008)
    mod_dir = staging_dir / uid_corrupt
    mod_dir.mkdir()
    # Invalid TES4 record magic
    (mod_dir / "Corrupted.esp").write_bytes(b"BAD_RECORD_MAGIC_AND_TRUNCATED")

    plugins_txt = game_dir / "plugins.txt"
    original_content = "*BaseMaster.esm\r\n"
    plugins_txt.write_text(original_content, encoding="utf-8")

    mock_deploy_svc = MagicMock()
    mock_deploy_svc.get_ordered_mods.return_value = [
        {"mod_uid": uid_corrupt, "order_index": 1000, "tier": "BODY", "enabled": True}
    ]
    mock_deploy_svc.get_enabled_staging_dirs.return_value = [mod_dir]

    sync_svc = PluginsTxtSyncService(
        db=db, deploy_order_service=mock_deploy_svc, header_parser=BethesdaHeaderParser()
    )

    report = sync_svc.validate_load_order(plugin)
    assert report.has_fatal_errors is True
    assert "Corrupted.esp" in report.malformed_headers
    assert "Invalid record magic" in report.malformed_headers["Corrupted.esp"]

    with pytest.raises(LoadOrderValidationError):
        sync_svc.sync_plugins_txt(plugin)
    assert plugins_txt.read_bytes() == original_content.encode("utf-8")

    launcher = GameLauncherService(db=db)
    monkeypatch.setattr(
        "dunamodmanager.core.services.bethesda.plugins_txt_service.PluginsTxtSyncService",
        lambda *_a, **_kw: sync_svc,
    )
    monkeypatch.setattr(launcher, "_launch_executable", MagicMock(side_effect=AssertionError()))
    with pytest.raises(LoadOrderValidationError):
        launcher.launch_game(plugin.domain_name, db=db)


def test_slot_quotas_and_synthetic_medium_capability_model(tmp_path: Path, request) -> None:
    """Verify slot limits and distinct medium plugin capability model.

    - Under medium_plugins_supported=True, 256 medium plugins occupy the medium slot class

      and do NOT overflow full limit (254).
    - Under medium_plugins_supported=False (classic engine), medium plugins fall back to

      full slots and overflow full limit.
    """
    game_dir = tmp_path / "game"
    data_dir = game_dir / "Data"
    data_dir.mkdir(parents=True)
    staging_dir = tmp_path / "staging"
    staging_dir.mkdir(parents=True)

    db_path = tmp_path / "test.db"
    db = DatabaseManager(db_path)
    request.addfinalizer(db.close)

    # 1. Base master in Data/
    (data_dir / "BaseMaster.esm").write_bytes(_build_tes4_record(flags=FLAG_MASTER))

    # Create 256 synthetic medium plugins
    medium_mod_dir = staging_dir / "medium_pack"
    medium_mod_dir.mkdir()
    for i in range(256):
        (medium_mod_dir / f"MediumPlugin_{i:03d}.esm").write_bytes(
            _build_tes4_record(flags=FLAG_MASTER | 0x400, masters=["BaseMaster.esm"])
        )

    mock_deploy_svc = MagicMock()
    mock_deploy_svc.get_ordered_mods.return_value = [
        {"mod_uid": "medium_pack", "order_index": 1000, "tier": "BODY", "enabled": True}
    ]
    mock_deploy_svc.get_enabled_staging_dirs.return_value = [medium_mod_dir]

    header_parser = BethesdaHeaderParser()
    sync_svc = PluginsTxtSyncService(
        db=db, deploy_order_service=mock_deploy_svc, header_parser=header_parser
    )

    # Case A: Modern engine supporting medium plugins
    plugin_medium = _create_synthetic_bethesda_plugin(
        game_dir,
        staging_dir,
        domain_name="test_medium_slots",
        medium_plugins_supported=True,
        medium_plugin_limit=256,
        full_plugin_limit=254,
    )
    plugin_medium.deploy_order.bethesda_header_format = STARFIELD_HEADER_FORMAT

    report_medium = sync_svc.validate_load_order(plugin_medium)
    assert report_medium.medium_plugins_supported is True
    assert report_medium.medium_plugin_count == 256
    assert report_medium.medium_plugin_limit == 256
    assert report_medium.full_plugin_count == 1  # Only BaseMaster.esm!
    assert report_medium.is_over_medium_limit is False
    assert report_medium.is_over_full_limit is False
    assert report_medium.has_fatal_errors is False
    assert report_medium.is_valid is True

    # Case B: Classic engine NOT supporting medium plugins
    plugin_classic = _create_synthetic_bethesda_plugin(
        game_dir,
        staging_dir,
        domain_name="test_classic_slots",
        medium_plugins_supported=False,
        full_plugin_limit=254,
    )

    report_classic = sync_svc.validate_load_order(plugin_classic)
    assert report_classic.medium_plugins_supported is False
    # Medium plugins counted as full plugins!
    assert report_classic.full_plugin_count == 257  # 1 BaseMaster + 256 plugins
    assert report_classic.is_over_full_limit is True
    assert report_classic.has_fatal_errors is True
    assert not report_classic.advisory_warnings

    # Case C: 257th medium plugin overflows medium quota when medium is supported
    (medium_mod_dir / "MediumPlugin_256.esm").write_bytes(
        _build_tes4_record(flags=FLAG_MASTER | 0x400, masters=["BaseMaster.esm"])
    )
    report_overflow = sync_svc.validate_load_order(plugin_medium)
    assert report_overflow.medium_plugin_count == 257
    assert report_overflow.is_over_medium_limit is True
    assert report_overflow.has_fatal_errors is True


def test_valid_cross_mod_interleaving_survives_and_launches_safely(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request,
) -> None:
    """Verify valid multi-mod dependency interleaving survives validation,

    syncs to disk in exact order, and launches successfully.
    """
    game_dir = tmp_path / "game"
    data_dir = game_dir / "Data"
    data_dir.mkdir(parents=True)
    staging_dir = tmp_path / "staging"
    staging_dir.mkdir(parents=True)

    db_path = tmp_path / "test.db"
    db = DatabaseManager(db_path)
    request.addfinalizer(db.close)

    plugin = _create_synthetic_bethesda_plugin(game_dir, staging_dir)
    plugin_registry.register(plugin)

    (data_dir / "BaseMaster.esm").write_bytes(_build_tes4_record(flags=FLAG_MASTER))

    uid_a = _create_mod_uid(db, plugin.domain_name, 2009)
    uid_b = _create_mod_uid(db, plugin.domain_name, 2010)

    # Mod A has ModA_Main.esp and ModA_Patch.esp (which requires ModB.esp)
    mod_a_dir = staging_dir / uid_a
    mod_a_dir.mkdir()
    (mod_a_dir / "ModA_Main.esp").write_bytes(
        _build_tes4_record(flags=0, masters=["BaseMaster.esm"])
    )
    (mod_a_dir / "ModA_Patch.esp").write_bytes(
        _build_tes4_record(flags=0, masters=["ModB.esp", "ModA_Main.esp"])
    )

    # Mod B has ModB.esp (requires ModA_Main.esp)
    mod_b_dir = staging_dir / uid_b
    mod_b_dir.mkdir()
    (mod_b_dir / "ModB.esp").write_bytes(_build_tes4_record(flags=0, masters=["ModA_Main.esp"]))

    # Interleaved order imported or saved in database:
    # 0: BaseMaster.esm
    # 1: ModA_Main.esp
    # 2: ModB.esp
    # 3: ModA_Patch.esp
    mock_db = MagicMock()
    mock_deploy_repo = MagicMock()
    saved_plugins = [
        {"plugin_name": "BaseMaster.esm", "load_index": 0, "enabled": 1, "tier": "HEAD"},
        {"plugin_name": "ModA_Main.esp", "load_index": 1, "enabled": 1, "tier": "BODY"},
        {"plugin_name": "ModB.esp", "load_index": 2, "enabled": 1, "tier": "BODY"},
        {"plugin_name": "ModA_Patch.esp", "load_index": 3, "enabled": 1, "tier": "BODY"},
    ]
    mock_deploy_repo.get_plugin_load_orders.return_value = saved_plugins
    mock_db.deploy_order = mock_deploy_repo

    mock_deploy_svc = MagicMock()
    mock_deploy_svc.get_ordered_mods.return_value = [
        {"mod_uid": uid_a, "order_index": 1000, "tier": "BODY", "enabled": True},
        {"mod_uid": uid_b, "order_index": 2000, "tier": "BODY", "enabled": True},
    ]
    mock_deploy_svc.get_enabled_staging_dirs.side_effect = lambda _d, mid, _p, **_kw: (
        [mod_a_dir] if mid == uid_a else [mod_b_dir]
    )

    sync_svc = PluginsTxtSyncService(
        db=mock_db, deploy_order_service=mock_deploy_svc, header_parser=BethesdaHeaderParser()
    )

    # 1. Validation should be 100% valid
    report = sync_svc.validate_load_order(plugin)
    assert report.has_fatal_errors is False
    assert report.is_valid is True
    assert report.missing_masters == {}
    assert report.disabled_masters == {}
    assert report.out_of_order_masters == {}
    assert report.cycles == []

    # 2. sync_plugins_txt succeeds
    sync_svc.sync_plugins_txt(plugin)
    plugins_txt = game_dir / "plugins.txt"
    lines = [
        line.lstrip("*").strip()
        for line in plugins_txt.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert lines == ["BaseMaster.esm", "ModA_Main.esp", "ModB.esp", "ModA_Patch.esp"]

    # 3. launch_game succeeds
    launcher = GameLauncherService(db=mock_db)
    monkeypatch.setattr(
        "dunamodmanager.core.services.bethesda.plugins_txt_service.PluginsTxtSyncService",
        lambda *_a, **_kw: sync_svc,
    )
    mock_launch_exec = MagicMock()
    monkeypatch.setattr(launcher, "_launch_executable", mock_launch_exec)
    launcher.launch_game(plugin.domain_name, db=mock_db)
    assert mock_launch_exec.called


def test_physically_missing_deployed_file_reported_as_malformed(tmp_path: Path, request) -> None:
    """Verify an active plugin whose deployed file is missing from disk is flagged as malformed."""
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

    uid = _create_mod_uid(db, plugin.domain_name, 2011)
    mod_dir = staging_dir / uid
    mod_dir.mkdir()
    plugin_path = mod_dir / "Vanished.esp"
    plugin_path.write_bytes(_build_tes4_record(flags=0, masters=["BaseMaster.esm"]))

    manifest = DeploymentManifest(
        mod_uid=uid,
        file_name="VanishedMod",
        deployed_files=[
            DeploymentRecord(
                rel_path="Vanished.esp",
                source_rel_path="Vanished.esp",
                strategy="symlink",
            )
        ],
    )
    manifest.save(mod_dir / ".dmm_manifest.json")
    deployed_symlink = data_dir / "Vanished.esp"
    deployed_symlink.symlink_to(plugin_path)

    mock_deploy_svc = MagicMock()
    mock_deploy_svc.get_ordered_mods.return_value = [
        {"mod_uid": uid, "order_index": 1000, "tier": "BODY", "enabled": True}
    ]
    mock_deploy_svc.get_enabled_staging_dirs.return_value = [mod_dir]

    sync_svc = PluginsTxtSyncService(
        db=db, deploy_order_service=mock_deploy_svc, header_parser=BethesdaHeaderParser()
    )

    # Discover active plugins while file still exists
    plugins = sync_svc.discover_active_plugins(plugin)

    # Now remove the physical file before validation/sync!
    plugin_path.unlink()

    report = sync_svc.validate_load_order(plugin, plugins=plugins)
    assert report.has_fatal_errors is True
    assert "Vanished.esp" in report.malformed_headers
    assert "missing or not deployed on disk" in report.malformed_headers["Vanished.esp"]

    with pytest.raises(LoadOrderValidationError):
        sync_svc.sync_plugins_txt(plugin)
