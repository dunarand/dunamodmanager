"""Integration tests for Bethesda publication safety and deployed timestamps.

Acceptance criteria covered:
- Safe backup rotation without removing live lists before replacement.
- Multi-file preparation and atomic consistency (preserving live files and backups
  across ENOSPC, EACCES, or replacement failure on second output).
- Applying legacy monotonic timestamps to deployed winning plugin files in Data/.
- Reversing load order updates mtimes in Data/ across copy, symlink, and hardlink strategies.
- Defining and verifying staging metadata effects (copy preserves staging inode mtime;
  hardlink and symlink update shared target/inode mtime).
- Timestamp permission failure is surfaced (not swallowed) and rolls back modified
  timestamps, lists, and backups.
- Database persistence failure rolls back applied timestamps and lists.
- Resilience: Rollback failure persists recovery ledger and raises RuntimeError.
"""

from __future__ import annotations

import errno
import os
import sqlite3
import stat
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.services.bethesda.header_parser import FLAG_MASTER
from dunamodmanager.core.services.bethesda.plugins_txt_service import PluginsTxtSyncService
from tests.test_doubles import create_bethesda_mod_uid as _create_mod_uid
from tests.test_doubles import create_synthetic_bethesda_plugin
from tests.unit.core.test_bethesda_header_parser import _build_tes4_record


def _create_synthetic_bethesda_plugin(
    game_dir: Path,
    staging_dir: Path,
    *,
    domain_name: str = "test_bethesda_game",
    prefix_active_asterisk: bool = True,
    sync_file_timestamps: bool = True,
    hardcoded_masters: list[str] | None = None,
    backup_retention: int = 5,
) -> BaseGamePlugin:
    """Create a synthetic Bethesda game plugin with configurable options."""
    return create_synthetic_bethesda_plugin(
        game_dir,
        staging_dir,
        domain_name=domain_name,
        prefix_active_asterisk=prefix_active_asterisk,
        sync_file_timestamps=sync_file_timestamps,
        hardcoded_masters=hardcoded_masters,
        backup_retention=backup_retention,
    )


def test_backup_rotation_preserves_live_list_without_removal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request
) -> None:
    """Backups rotate without removing the live list at any point."""
    game_dir = tmp_path / "game"
    data_dir = game_dir / "Data"
    data_dir.mkdir(parents=True)
    staging_dir = tmp_path / "staging"
    staging_dir.mkdir(parents=True)

    db = DatabaseManager(tmp_path / "test.db")
    request.addfinalizer(db.close)
    plugin = _create_synthetic_bethesda_plugin(game_dir, staging_dir, sync_file_timestamps=False)
    (data_dir / "BaseMaster.esm").write_bytes(_build_tes4_record(flags=FLAG_MASTER))

    uid1 = _create_mod_uid(db, plugin.domain_name, 1001)
    mod1_dir = staging_dir / uid1
    mod1_dir.mkdir()
    (mod1_dir / "Alpha.esp").write_bytes(_build_tes4_record(flags=0))

    mock_deploy_svc = MagicMock()
    mock_deploy_svc.get_ordered_mods.return_value = [
        {"mod_uid": uid1, "order_index": 1000, "tier": "BODY"}
    ]

    sync_svc = PluginsTxtSyncService(db=db, deploy_order_service=mock_deploy_svc)

    # 1. First sync creates initial plugins.txt
    sync_svc.sync_plugins_txt(plugin)
    plugins_txt = game_dir / "plugins.txt"
    assert plugins_txt.exists()
    content_v1 = plugins_txt.read_text(encoding="utf-8")
    assert "*Alpha.esp" in content_v1
    assert not (game_dir / "plugins.txt.dmm.bak").exists()

    # 2. Add second mod
    uid2 = _create_mod_uid(db, plugin.domain_name, 1002)
    mod2_dir = staging_dir / uid2
    mod2_dir.mkdir()
    (mod2_dir / "Beta.esp").write_bytes(_build_tes4_record(flags=0))
    mock_deploy_svc.get_ordered_mods.return_value = [
        {"mod_uid": uid1, "order_index": 1000, "tier": "BODY"},
        {"mod_uid": uid2, "order_index": 2000, "tier": "BODY"},
    ]

    original_replace = os.replace
    replaced = []

    def _observe_replace(src, dst) -> None:
        original_replace(src, dst)
        assert plugins_txt.is_file()
        replaced.append(Path(dst))

    monkeypatch.setattr(os, "replace", _observe_replace)
    sync_svc.sync_plugins_txt(plugin)

    assert game_dir / "plugins.txt.dmm.bak" in replaced
    content_v2 = plugins_txt.read_text(encoding="utf-8")
    assert "*Beta.esp" in content_v2

    # Check backup holds v1
    bak_base = game_dir / "plugins.txt.dmm.bak"
    assert bak_base.exists()
    assert bak_base.read_text(encoding="utf-8") == content_v1

    # 3. Third sync creates backup .1
    uid3 = _create_mod_uid(db, plugin.domain_name, 1003)
    mod3_dir = staging_dir / uid3
    mod3_dir.mkdir()
    (mod3_dir / "Gamma.esp").write_bytes(_build_tes4_record(flags=0))
    mock_deploy_svc.get_ordered_mods.return_value = [
        {"mod_uid": uid1, "order_index": 1000, "tier": "BODY"},
        {"mod_uid": uid2, "order_index": 2000, "tier": "BODY"},
        {"mod_uid": uid3, "order_index": 3000, "tier": "BODY"},
    ]

    sync_svc.sync_plugins_txt(plugin)
    content_v3 = plugins_txt.read_text(encoding="utf-8")
    assert "*Gamma.esp" in content_v3
    assert bak_base.read_text(encoding="utf-8") == content_v2
    bak_1 = game_dir / "plugins.txt.dmm.bak.1"
    assert bak_1.exists()
    assert bak_1.read_text(encoding="utf-8") == content_v1


@pytest.fixture
def list_publication(tmp_path: Path) -> tuple[PluginsTxtSyncService, BaseGamePlugin, Path]:
    data_dir = tmp_path / "Data"
    data_dir.mkdir()
    (data_dir / "BaseMaster.esm").write_bytes(_build_tes4_record(flags=FLAG_MASTER))
    plugin = _create_synthetic_bethesda_plugin(
        tmp_path, tmp_path / "staging", sync_file_timestamps=False
    )
    deploy_service = MagicMock()
    deploy_service.get_ordered_mods.return_value = []
    sync_service = PluginsTxtSyncService(db=None, deploy_order_service=deploy_service)
    return sync_service, plugin, tmp_path / "plugins.txt"


def _seed_list_backups(target: Path, count: int) -> dict[Path, bytes]:
    snapshot = {target: b"*Current.esp\r\n"}
    base_name = f"{target.name}.dmm.bak"
    for slot in range(count):
        path = target.with_name(f"{base_name}.{slot}" if slot else base_name)
        snapshot[path] = f"*Previous{slot}.esp\r\n".encode()
    for path, content in snapshot.items():
        path.write_bytes(content)
    return snapshot


@pytest.mark.parametrize(("previous_retention", "retention"), [(1, 1), (6, 1), (6, 3)])
def test_plugins_txt_keeps_only_the_requested_backup_history(
    list_publication, previous_retention: int, retention: int
) -> None:
    service, plugin, target = list_publication
    previous = _seed_list_backups(target, previous_retention)
    plugin.deploy_order.backup_retention = retention

    service.sync_plugins_txt(plugin, profile_id="default")

    base = target.with_name(f"{target.name}.dmm.bak")
    kept = [base, *(base.with_name(f"{base.name}.{i}") for i in range(1, retention))]
    assert target.read_bytes() == b"*BaseMaster.esm\r\n"
    assert set(target.parent.glob(f"{base.name}*")) == set(kept)
    assert [path.read_bytes() for path in kept] == list(previous.values())[:retention]


def test_backup_preparation_disk_full_preserves_existing_history(
    list_publication, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, plugin, target = list_publication
    previous = _seed_list_backups(target, 6)
    plugin.deploy_order.backup_retention = 1
    real_fsync = os.fsync
    failure = OSError(errno.ENOSPC, "cannot sync replacement backup")
    at_failure = None

    def _fail_backup_sync(fd: int) -> None:
        nonlocal at_failure
        if at_failure is None and any(
            os.path.samestat(os.fstat(fd), path.stat())
            for path in target.parent.glob("*plugins.txt.dmm.bak.tmp.*")
        ):
            at_failure = {path: path.read_bytes() for path in previous if path.exists()}
        if at_failure is not None:
            raise failure
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", _fail_backup_sync)
    with pytest.raises(OSError) as exc_info:
        service.sync_plugins_txt(plugin, profile_id="default")

    assert exc_info.value is failure
    assert at_failure == previous
    assert {
        path: path.read_bytes() for path in target.parent.iterdir() if path.is_file()
    } == previous


def test_second_output_failure_restores_pruned_backup_history(
    list_publication, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, plugin, target = list_publication
    loadorder = target.with_name("loadorder.txt")
    previous = _seed_list_backups(target, 6) | _seed_list_backups(loadorder, 6)
    plugin.deploy_order.backup_retention = 1
    real_replace = os.replace
    failure = PermissionError(errno.EACCES, "cannot publish load order")

    def _fail_second_publication(src, dst) -> None:
        if dst == loadorder:
            assert target.read_bytes() == b"*BaseMaster.esm\r\n"
            # Two-phase backup rotation preserves existing slots until all outputs commit.
            assert target.with_name("plugins.txt.dmm.bak.5").exists()
            raise failure
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", _fail_second_publication)
    with pytest.raises(PermissionError) as exc_info:
        service.sync_plugins_txt(plugin, profile_id="default")

    assert exc_info.value is failure
    assert {
        path: path.read_bytes() for path in target.parent.iterdir() if path.is_file()
    } == previous


def test_publication_syncs_the_output_directory_after_replacement(
    list_publication, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, plugin, target = list_publication
    _seed_list_backups(target, 1)
    loadorder = target.with_name("loadorder.txt")
    loadorder.write_bytes(b"Current.esp\r\n")
    real_fsync = os.fsync
    after_publication = []

    def _observe_fsync(fd: int) -> None:
        info = os.fstat(fd)
        if stat.S_ISDIR(info.st_mode) and os.path.samestat(info, target.parent.stat()):
            after_publication.append((target.read_bytes(), loadorder.read_bytes()))
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", _observe_fsync)
    service.sync_plugins_txt(plugin, profile_id="default")

    assert (b"*BaseMaster.esm\r\n", b"Current.esp\r\n") in after_publication
    assert (b"*BaseMaster.esm\r\n", b"BaseMaster.esm\r\n") in after_publication
    first_idx = after_publication.index((b"*BaseMaster.esm\r\n", b"Current.esp\r\n"))
    second_idx = after_publication.index((b"*BaseMaster.esm\r\n", b"BaseMaster.esm\r\n"))
    assert first_idx < second_idx


def test_stage_failure_preserves_live_lists_and_backups(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request,
) -> None:
    """Failure during output staging leaves previous usable lists and backups intact."""
    game_dir = tmp_path / "game"
    data_dir = game_dir / "Data"
    data_dir.mkdir(parents=True)
    staging_dir = tmp_path / "staging"
    staging_dir.mkdir(parents=True)

    db = DatabaseManager(tmp_path / "test.db")
    request.addfinalizer(db.close)
    plugin = _create_synthetic_bethesda_plugin(game_dir, staging_dir, sync_file_timestamps=False)
    (data_dir / "BaseMaster.esm").write_bytes(_build_tes4_record(flags=FLAG_MASTER))

    uid1 = _create_mod_uid(db, plugin.domain_name, 1001)
    mod1_dir = staging_dir / uid1
    mod1_dir.mkdir()
    (mod1_dir / "Alpha.esp").write_bytes(_build_tes4_record(flags=0))

    mock_deploy_svc = MagicMock()
    mock_deploy_svc.get_ordered_mods.return_value = [
        {"mod_uid": uid1, "order_index": 1000, "tier": "BODY"}
    ]

    sync_svc = PluginsTxtSyncService(db=db, deploy_order_service=mock_deploy_svc)
    sync_svc.sync_plugins_txt(plugin)

    plugins_txt = game_dir / "plugins.txt"
    loadorder_txt = game_dir / "loadorder.txt"
    original_plugins_bytes = plugins_txt.read_bytes()
    original_lo_bytes = loadorder_txt.read_bytes()

    # Now add another mod and inject ENOSPC during mkstemp for loadorder.txt
    uid2 = _create_mod_uid(db, plugin.domain_name, 1002)
    mod2_dir = staging_dir / uid2
    mod2_dir.mkdir()
    (mod2_dir / "Beta.esp").write_bytes(_build_tes4_record(flags=0))
    mock_deploy_svc.get_ordered_mods.return_value = [
        {"mod_uid": uid1, "order_index": 1000, "tier": "BODY"},
        {"mod_uid": uid2, "order_index": 2000, "tier": "BODY"},
    ]

    import tempfile

    real_mkstemp = tempfile.mkstemp

    def _failing_mkstemp(*args: object, **kwargs: object) -> tuple[int, str]:
        prefix = str(kwargs.get("prefix", ""))
        if "loadorder.txt" in prefix:
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_mkstemp(*args, **kwargs)

    monkeypatch.setattr(tempfile, "mkstemp", _failing_mkstemp)

    with pytest.raises(OSError) as exc_info:
        sync_svc.sync_plugins_txt(plugin)
    assert exc_info.value.errno == errno.ENOSPC

    # Both live files MUST retain their original usable bytes!
    assert plugins_txt.read_bytes() == original_plugins_bytes
    assert loadorder_txt.read_bytes() == original_lo_bytes
    # No temporary .dmm_new files remain
    staged_leftovers = list(game_dir.glob("*.dmm_new.*"))
    assert not staged_leftovers


def test_replace_failure_on_second_file_rolls_back_first_file_and_backups(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request,
) -> None:
    """If replacing the second file fails, the first file and its backups roll back."""
    game_dir = tmp_path / "game"
    data_dir = game_dir / "Data"
    data_dir.mkdir(parents=True)
    staging_dir = tmp_path / "staging"
    staging_dir.mkdir(parents=True)

    db = DatabaseManager(tmp_path / "test.db")
    request.addfinalizer(db.close)
    plugin = _create_synthetic_bethesda_plugin(game_dir, staging_dir, sync_file_timestamps=False)
    (data_dir / "BaseMaster.esm").write_bytes(_build_tes4_record(flags=FLAG_MASTER))

    uid1 = _create_mod_uid(db, plugin.domain_name, 1001)
    mod1_dir = staging_dir / uid1
    mod1_dir.mkdir()
    (mod1_dir / "Alpha.esp").write_bytes(_build_tes4_record(flags=0))

    mock_deploy_svc = MagicMock()
    mock_deploy_svc.get_ordered_mods.return_value = [
        {"mod_uid": uid1, "order_index": 1000, "tier": "BODY"}
    ]

    sync_svc = PluginsTxtSyncService(db=db, deploy_order_service=mock_deploy_svc)
    sync_svc.sync_plugins_txt(plugin)

    plugins_txt = game_dir / "plugins.txt"
    loadorder_txt = game_dir / "loadorder.txt"
    initial_plugins_bytes = plugins_txt.read_bytes()
    initial_lo_bytes = loadorder_txt.read_bytes()

    # Now add Beta.esp
    uid2 = _create_mod_uid(db, plugin.domain_name, 1002)
    mod2_dir = staging_dir / uid2
    mod2_dir.mkdir()
    (mod2_dir / "Beta.esp").write_bytes(_build_tes4_record(flags=0))
    mock_deploy_svc.get_ordered_mods.return_value = [
        {"mod_uid": uid1, "order_index": 1000, "tier": "BODY"},
        {"mod_uid": uid2, "order_index": 2000, "tier": "BODY"},
    ]

    # Inject failure when replacing loadorder.txt (plugins.txt replacement succeeds first)
    real_replace = os.replace

    def _failing_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        dst_str = str(dst)
        if dst_str.endswith("loadorder.txt"):
            raise PermissionError("EACCES: permission denied on loadorder.txt commit")
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", _failing_replace)

    with pytest.raises(PermissionError, match="EACCES"):
        sync_svc.sync_plugins_txt(plugin)

    # plugins.txt MUST have rolled back to its initial bytes
    assert plugins_txt.read_bytes() == initial_plugins_bytes
    assert loadorder_txt.read_bytes() == initial_lo_bytes
    # No temporary files left behind
    assert not list(game_dir.glob("*.dmm_new.*"))


def test_legacy_timestamps_copy_deployment_updates_data_dir_and_preserves_staging(
    tmp_path: Path,
    request,
) -> None:
    """Timestamps apply to Data/ copies while preserving separate staging inodes."""
    game_dir = tmp_path / "game"
    data_dir = game_dir / "Data"
    data_dir.mkdir(parents=True)
    staging_dir = tmp_path / "staging"
    staging_dir.mkdir(parents=True)

    db = DatabaseManager(tmp_path / "test.db")
    request.addfinalizer(db.close)
    plugin = _create_synthetic_bethesda_plugin(game_dir, staging_dir, sync_file_timestamps=True)
    (data_dir / "BaseMaster.esm").write_bytes(_build_tes4_record(flags=FLAG_MASTER))

    uid1 = _create_mod_uid(db, plugin.domain_name, 1001)
    mod1_dir = staging_dir / uid1
    mod1_dir.mkdir()
    staged_alpha = mod1_dir / "Alpha.esp"
    staged_alpha.write_bytes(_build_tes4_record(flags=0))

    uid2 = _create_mod_uid(db, plugin.domain_name, 1002)
    mod2_dir = staging_dir / uid2
    mod2_dir.mkdir()
    staged_beta = mod2_dir / "Beta.esp"
    staged_beta.write_bytes(_build_tes4_record(flags=0))

    # Deploy via COPY strategy into Data/ (separate inodes)
    deployed_alpha = data_dir / "Alpha.esp"
    deployed_beta = data_dir / "Beta.esp"
    deployed_alpha.write_bytes(staged_alpha.read_bytes())
    deployed_beta.write_bytes(staged_beta.read_bytes())

    assert not os.path.samefile(deployed_alpha, staged_alpha)
    assert not os.path.samefile(deployed_beta, staged_beta)

    # Set arbitrary distinct initial timestamps on staging files
    initial_staged_alpha_mtime = 1_000_000.0
    initial_staged_beta_mtime = 2_000_000.0
    os.utime(staged_alpha, (initial_staged_alpha_mtime, initial_staged_alpha_mtime))
    os.utime(staged_beta, (initial_staged_beta_mtime, initial_staged_beta_mtime))

    mock_deploy_svc = MagicMock()
    # 1. Forward order: Alpha (1000) then Beta (2000)
    mock_deploy_svc.get_ordered_mods.return_value = [
        {"mod_uid": uid1, "order_index": 1000, "tier": "BODY"},
        {"mod_uid": uid2, "order_index": 2000, "tier": "BODY"},
    ]

    sync_svc = PluginsTxtSyncService(db=db, deploy_order_service=mock_deploy_svc)
    sync_svc.sync_plugins_txt(plugin)

    # The engine reads Data/ plugins: Alpha must have earlier mtime than Beta
    mtime_alpha_1 = deployed_alpha.stat().st_mtime
    mtime_beta_1 = deployed_beta.stat().st_mtime
    assert mtime_alpha_1 < mtime_beta_1

    # Staging files (separate inodes) MUST remain untouched!
    assert staged_alpha.stat().st_mtime == initial_staged_alpha_mtime
    assert staged_beta.stat().st_mtime == initial_staged_beta_mtime

    # 2. Reverse order: Beta (1000) then Alpha (2000)
    mock_deploy_svc.get_ordered_mods.return_value = [
        {"mod_uid": uid2, "order_index": 1000, "tier": "BODY"},
        {"mod_uid": uid1, "order_index": 2000, "tier": "BODY"},
    ]

    sync_svc.sync_plugins_txt(plugin)

    # The engine reads Data/ plugins: Beta must now have earlier mtime than Alpha!
    mtime_beta_2 = deployed_beta.stat().st_mtime
    mtime_alpha_2 = deployed_alpha.stat().st_mtime
    assert mtime_beta_2 < mtime_alpha_2

    # Staging files still retain their original metadata!
    assert staged_alpha.stat().st_mtime == initial_staged_alpha_mtime
    assert staged_beta.stat().st_mtime == initial_staged_beta_mtime


def test_legacy_timestamps_symlink_and_hardlink_deployment(tmp_path: Path, request) -> None:
    """Symlink and hardlink deployments reflect monotonic mtime in Data/."""
    game_dir = tmp_path / "game"
    data_dir = game_dir / "Data"
    data_dir.mkdir(parents=True)
    staging_dir = tmp_path / "staging"
    staging_dir.mkdir(parents=True)

    db = DatabaseManager(tmp_path / "test.db")
    request.addfinalizer(db.close)
    plugin = _create_synthetic_bethesda_plugin(game_dir, staging_dir, sync_file_timestamps=True)
    (data_dir / "BaseMaster.esm").write_bytes(_build_tes4_record(flags=FLAG_MASTER))

    uid1 = _create_mod_uid(db, plugin.domain_name, 1001)
    mod1_dir = staging_dir / uid1
    mod1_dir.mkdir()
    staged_sym = mod1_dir / "SymMod.esp"
    staged_sym.write_bytes(_build_tes4_record(flags=0))

    uid2 = _create_mod_uid(db, plugin.domain_name, 1002)
    mod2_dir = staging_dir / uid2
    mod2_dir.mkdir()
    staged_hard = mod2_dir / "HardMod.esp"
    staged_hard.write_bytes(_build_tes4_record(flags=0))

    # SymMod deployed via symlink
    deployed_sym = data_dir / "SymMod.esp"
    deployed_sym.symlink_to(staged_sym)

    # HardMod deployed via hardlink
    deployed_hard = data_dir / "HardMod.esp"
    os.link(staged_hard, deployed_hard)
    assert os.path.samefile(deployed_hard, staged_hard)

    mock_deploy_svc = MagicMock()
    # 1. Forward order: SymMod (1000) then HardMod (2000)
    mock_deploy_svc.get_ordered_mods.return_value = [
        {"mod_uid": uid1, "order_index": 1000, "tier": "BODY"},
        {"mod_uid": uid2, "order_index": 2000, "tier": "BODY"},
    ]

    sync_svc = PluginsTxtSyncService(db=db, deploy_order_service=mock_deploy_svc)
    sync_svc.sync_plugins_txt(plugin)

    assert deployed_sym.stat().st_mtime < deployed_hard.stat().st_mtime

    # For hardlinks, shared inode effect means staging file mtime matches deployed mtime
    assert staged_hard.stat().st_mtime == deployed_hard.stat().st_mtime
    # For symlinks, target in staging also reflects the timestamp
    assert staged_sym.stat().st_mtime == deployed_sym.stat().st_mtime

    # 2. Reverse order: HardMod (1000) then SymMod (2000)
    mock_deploy_svc.get_ordered_mods.return_value = [
        {"mod_uid": uid2, "order_index": 1000, "tier": "BODY"},
        {"mod_uid": uid1, "order_index": 2000, "tier": "BODY"},
    ]

    sync_svc.sync_plugins_txt(plugin)
    assert deployed_hard.stat().st_mtime < deployed_sym.stat().st_mtime


def test_timestamp_failure_rolls_back_modified_timestamps_and_lists(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request,
) -> None:
    """Timestamp failure surfaces and rolls back prior timestamps and lists."""
    game_dir = tmp_path / "game"
    data_dir = game_dir / "Data"
    data_dir.mkdir(parents=True)
    staging_dir = tmp_path / "staging"
    staging_dir.mkdir(parents=True)

    db = DatabaseManager(tmp_path / "test.db")
    request.addfinalizer(db.close)
    plugin = _create_synthetic_bethesda_plugin(game_dir, staging_dir, sync_file_timestamps=True)
    (data_dir / "BaseMaster.esm").write_bytes(_build_tes4_record(flags=FLAG_MASTER))

    uid1 = _create_mod_uid(db, plugin.domain_name, 1001)
    mod1_dir = staging_dir / uid1
    mod1_dir.mkdir()
    (mod1_dir / "Alpha.esp").write_bytes(_build_tes4_record(flags=0))

    uid2 = _create_mod_uid(db, plugin.domain_name, 1002)
    mod2_dir = staging_dir / uid2
    mod2_dir.mkdir()
    (mod2_dir / "Beta.esp").write_bytes(_build_tes4_record(flags=0))

    # Initial deployment
    dep_alpha = data_dir / "Alpha.esp"
    dep_beta = data_dir / "Beta.esp"
    dep_alpha.write_bytes((mod1_dir / "Alpha.esp").read_bytes())
    dep_beta.write_bytes((mod2_dir / "Beta.esp").read_bytes())

    mock_deploy_svc = MagicMock()
    mock_deploy_svc.get_ordered_mods.return_value = [
        {"mod_uid": uid1, "order_index": 1000, "tier": "BODY"},
        {"mod_uid": uid2, "order_index": 2000, "tier": "BODY"},
    ]

    sync_svc = PluginsTxtSyncService(db=db, deploy_order_service=mock_deploy_svc)
    sync_svc.sync_plugins_txt(plugin)

    plugins_txt = game_dir / "plugins.txt"
    initial_plugins_bytes = plugins_txt.read_bytes()
    initial_alpha_mtime = dep_alpha.stat().st_mtime
    initial_beta_mtime = dep_beta.stat().st_mtime

    # Reverse order and fail on Beta
    mock_deploy_svc.get_ordered_mods.return_value = [
        {"mod_uid": uid2, "order_index": 1000, "tier": "BODY"},
        {"mod_uid": uid1, "order_index": 2000, "tier": "BODY"},
    ]

    real_utime = os.utime

    def _failing_utime(path: str | os.PathLike[str], times: tuple[float, float]) -> None:
        path_str = str(path)
        if "Alpha.esp" in path_str:
            raise PermissionError("EACCES: permission denied on Alpha.esp utime")
        real_utime(path, times)

    monkeypatch.setattr(os, "utime", _failing_utime)

    with pytest.raises(PermissionError, match="EACCES"):
        sync_svc.sync_plugins_txt(plugin)

    # All timestamps must have been restored!
    assert dep_alpha.stat().st_mtime == initial_alpha_mtime
    assert dep_beta.stat().st_mtime == initial_beta_mtime
    # plugins.txt must have rolled back to initial content!
    assert plugins_txt.read_bytes() == initial_plugins_bytes


@pytest.mark.parametrize("failure_type", [sqlite3.OperationalError, TypeError])
def test_database_persistence_failure_rolls_back_timestamps_and_lists(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure_type: type[Exception],
    request,
) -> None:
    """Database failure rolls back applied timestamps, list files, and database state."""
    game_dir = tmp_path / "game"
    data_dir = game_dir / "Data"
    data_dir.mkdir(parents=True)
    staging_dir = tmp_path / "staging"
    staging_dir.mkdir(parents=True)

    db = DatabaseManager(tmp_path / "test.db")
    request.addfinalizer(db.close)
    plugin = _create_synthetic_bethesda_plugin(game_dir, staging_dir, sync_file_timestamps=True)
    (data_dir / "BaseMaster.esm").write_bytes(_build_tes4_record(flags=FLAG_MASTER))

    uid1 = _create_mod_uid(db, plugin.domain_name, 1001)
    mod1_dir = staging_dir / uid1
    mod1_dir.mkdir()
    (mod1_dir / "Alpha.esp").write_bytes(_build_tes4_record(flags=0))

    dep_alpha = data_dir / "Alpha.esp"
    dep_alpha.write_bytes((mod1_dir / "Alpha.esp").read_bytes())

    mock_deploy_svc = MagicMock()
    mock_deploy_svc.get_ordered_mods.return_value = [
        {"mod_uid": uid1, "order_index": 1000, "tier": "BODY"}
    ]

    sync_svc = PluginsTxtSyncService(db=db, deploy_order_service=mock_deploy_svc)
    sync_svc.sync_plugins_txt(plugin)

    plugins_txt = game_dir / "plugins.txt"
    initial_plugins_bytes = plugins_txt.read_bytes()
    initial_alpha_mtime = dep_alpha.stat().st_mtime
    initial_db_rows = db.deploy_order.get_plugin_load_orders(plugin.domain_name, "default")
    assert len(initial_db_rows) == 2

    # Add Beta.esp
    uid2 = _create_mod_uid(db, plugin.domain_name, 1002)
    mod2_dir = staging_dir / uid2
    mod2_dir.mkdir()
    (mod2_dir / "Beta.esp").write_bytes(_build_tes4_record(flags=0))
    dep_beta = data_dir / "Beta.esp"
    dep_beta.write_bytes((mod2_dir / "Beta.esp").read_bytes())
    initial_beta_mtime = 500_000.0
    os.utime(dep_beta, (initial_beta_mtime, initial_beta_mtime))

    mock_deploy_svc.get_ordered_mods.return_value = [
        {"mod_uid": uid1, "order_index": 1000, "tier": "BODY"},
        {"mod_uid": uid2, "order_index": 2000, "tier": "BODY"},
    ]

    save_calls: list[dict[str, object]] = []

    # A persistence error must propagate without retrying an older API signature.
    def _failing_db_save(*args: object, **kwargs: object) -> None:
        save_calls.append(kwargs)
        raise failure_type("simulated persistence failure")

    monkeypatch.setattr(db.deploy_order, "set_plugin_load_orders", _failing_db_save)

    with pytest.raises(failure_type, match="simulated persistence failure"):
        sync_svc.sync_plugins_txt(plugin)

    assert len(save_calls) == 1
    assert save_calls[0]["replace"] is True
    # 1. Timestamps must be restored!
    assert dep_alpha.stat().st_mtime == initial_alpha_mtime
    assert dep_beta.stat().st_mtime == initial_beta_mtime
    # 2. plugins.txt must be restored!
    assert plugins_txt.read_bytes() == initial_plugins_bytes
    # 3. DB records must be restored!
    restored_db_rows = db.deploy_order.get_plugin_load_orders(plugin.domain_name, "default")
    assert len(restored_db_rows) == 2
    assert {r["plugin_name"] for r in restored_db_rows} == {"BaseMaster.esm", "Alpha.esp"}


def test_rollback_failure_persists_recovery_ledger(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request,
) -> None:
    """Verify resilience: If rollback hits an unexpected OSError, a recovery ledger is saved."""
    game_dir = tmp_path / "game"
    data_dir = game_dir / "Data"
    data_dir.mkdir(parents=True)
    staging_dir = tmp_path / "staging"
    staging_dir.mkdir(parents=True)

    db = DatabaseManager(tmp_path / "test.db")
    request.addfinalizer(db.close)
    plugin = _create_synthetic_bethesda_plugin(game_dir, staging_dir, sync_file_timestamps=False)
    (data_dir / "BaseMaster.esm").write_bytes(_build_tes4_record(flags=FLAG_MASTER))

    uid1 = _create_mod_uid(db, plugin.domain_name, 1001)
    mod1_dir = staging_dir / uid1
    mod1_dir.mkdir()
    (mod1_dir / "Alpha.esp").write_bytes(_build_tes4_record(flags=0))

    mock_deploy_svc = MagicMock()
    mock_deploy_svc.get_ordered_mods.return_value = [
        {"mod_uid": uid1, "order_index": 1000, "tier": "BODY"}
    ]

    sync_svc = PluginsTxtSyncService(db=db, deploy_order_service=mock_deploy_svc)
    sync_svc.sync_plugins_txt(plugin)

    # Inject failure during DB save, AND fail rollback of list file
    def _failing_db_save(*args: object, **kwargs: object) -> None:
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(db.deploy_order, "set_plugin_load_orders", _failing_db_save)

    def _failing_rollback_plan(plan: object) -> None:
        raise OSError(errno.EIO, "Hardware I/O error during rollback")

    monkeypatch.setattr(sync_svc, "_rollback_list_plan", _failing_rollback_plan)

    with pytest.raises(RuntimeError, match="Bethesda publication rollback failed"):
        sync_svc.sync_plugins_txt(plugin)

    # Check that a recovery ledger was written
    recovery_ledgers = list(game_dir.glob(".dmm_bethesda_recovery_*.json"))
    assert len(recovery_ledgers) == 1
    ledger_text = recovery_ledgers[0].read_text(encoding="utf-8")
    assert "Hardware I/O error during rollback" in ledger_text
    assert plugin.domain_name in ledger_text


def test_second_backup_rotation_commit_failure_restores_first_file_backups(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request,
) -> None:
    """If commit_backup_rotation fails for loadorder.txt, plugins.txt backups un-rotate."""
    from dunamodmanager.core.services.bethesda import plugins_txt_service as pts_mod

    game_dir = tmp_path / "game"
    data_dir = game_dir / "Data"
    data_dir.mkdir(parents=True)
    staging_dir = tmp_path / "staging"
    staging_dir.mkdir(parents=True)

    db = DatabaseManager(tmp_path / "test.db")
    request.addfinalizer(db.close)
    plugin = _create_synthetic_bethesda_plugin(
        game_dir, staging_dir, sync_file_timestamps=False, backup_retention=3
    )
    (data_dir / "BaseMaster.esm").write_bytes(_build_tes4_record(flags=FLAG_MASTER))

    uid1 = _create_mod_uid(db, plugin.domain_name, 1001)
    mod1_dir = staging_dir / uid1
    mod1_dir.mkdir()
    (mod1_dir / "Alpha.esp").write_bytes(_build_tes4_record(flags=0))

    mock_deploy_svc = MagicMock()
    mock_deploy_svc.get_ordered_mods.return_value = [
        {"mod_uid": uid1, "order_index": 1000, "tier": "BODY"}
    ]

    sync_svc = PluginsTxtSyncService(db=db, deploy_order_service=mock_deploy_svc)
    sync_svc.sync_plugins_txt(plugin)

    # Create a second generation so backup history already exists before failure
    uid2 = _create_mod_uid(db, plugin.domain_name, 1002)
    mod2_dir = staging_dir / uid2
    mod2_dir.mkdir()
    (mod2_dir / "Beta.esp").write_bytes(_build_tes4_record(flags=0))
    mock_deploy_svc.get_ordered_mods.return_value = [
        {"mod_uid": uid1, "order_index": 1000, "tier": "BODY"},
        {"mod_uid": uid2, "order_index": 2000, "tier": "BODY"},
    ]
    sync_svc.sync_plugins_txt(plugin)

    plugins_txt = game_dir / "plugins.txt"
    loadorder_txt = game_dir / "loadorder.txt"
    before_plugins = plugins_txt.read_bytes()
    before_loadorder = loadorder_txt.read_bytes()
    before_plugins_backups = {
        p.name: p.read_bytes() for p in sorted(game_dir.glob("plugins.txt.dmm.bak*"))
    }
    assert before_plugins_backups

    # Trigger a third publication where commit_backup_rotation succeeds on plugins.txt
    # and fails on loadorder.txt.
    uid3 = _create_mod_uid(db, plugin.domain_name, 1003)
    mod3_dir = staging_dir / uid3
    mod3_dir.mkdir()
    (mod3_dir / "Gamma.esp").write_bytes(_build_tes4_record(flags=0))
    mock_deploy_svc.get_ordered_mods.return_value = [
        {"mod_uid": uid1, "order_index": 1000, "tier": "BODY"},
        {"mod_uid": uid2, "order_index": 2000, "tier": "BODY"},
        {"mod_uid": uid3, "order_index": 3000, "tier": "BODY"},
    ]

    real_commit = pts_mod.commit_backup_rotation

    def _fail_second_commit(plan):
        if plan.target_path.name == "loadorder.txt":
            raise OSError(errno.EIO, "Simulated loadorder rotation commit failure")
        return real_commit(plan)

    monkeypatch.setattr(pts_mod, "commit_backup_rotation", _fail_second_commit)

    with pytest.raises(OSError, match="Simulated loadorder rotation commit failure"):
        sync_svc.sync_plugins_txt(plugin)

    assert plugins_txt.read_bytes() == before_plugins
    assert loadorder_txt.read_bytes() == before_loadorder
    after_plugins_backups = {
        p.name: p.read_bytes() for p in sorted(game_dir.glob("plugins.txt.dmm.bak*"))
    }
    assert after_plugins_backups == before_plugins_backups


def test_save_revision_state_failure_restores_all_backup_generations(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request,
) -> None:
    """If _save_revision_state fails after rotations commit, all backups are restored."""
    game_dir = tmp_path / "game"
    data_dir = game_dir / "Data"
    data_dir.mkdir(parents=True)
    staging_dir = tmp_path / "staging"
    staging_dir.mkdir(parents=True)

    db = DatabaseManager(tmp_path / "test.db")
    request.addfinalizer(db.close)
    plugin = _create_synthetic_bethesda_plugin(
        game_dir, staging_dir, sync_file_timestamps=False, backup_retention=3
    )
    (data_dir / "BaseMaster.esm").write_bytes(_build_tes4_record(flags=FLAG_MASTER))

    uid1 = _create_mod_uid(db, plugin.domain_name, 1001)
    mod1_dir = staging_dir / uid1
    mod1_dir.mkdir()
    (mod1_dir / "Alpha.esp").write_bytes(_build_tes4_record(flags=0))

    mock_deploy_svc = MagicMock()
    mock_deploy_svc.get_ordered_mods.return_value = [
        {"mod_uid": uid1, "order_index": 1000, "tier": "BODY"}
    ]

    sync_svc = PluginsTxtSyncService(db=db, deploy_order_service=mock_deploy_svc)
    sync_svc.sync_plugins_txt(plugin)

    uid2 = _create_mod_uid(db, plugin.domain_name, 1002)
    mod2_dir = staging_dir / uid2
    mod2_dir.mkdir()
    (mod2_dir / "Beta.esp").write_bytes(_build_tes4_record(flags=0))
    mock_deploy_svc.get_ordered_mods.return_value = [
        {"mod_uid": uid1, "order_index": 1000, "tier": "BODY"},
        {"mod_uid": uid2, "order_index": 2000, "tier": "BODY"},
    ]
    sync_svc.sync_plugins_txt(plugin)

    plugins_txt = game_dir / "plugins.txt"
    loadorder_txt = game_dir / "loadorder.txt"
    before_plugins = plugins_txt.read_bytes()
    before_loadorder = loadorder_txt.read_bytes()
    before_plugins_backups = {
        p.name: p.read_bytes() for p in sorted(game_dir.glob("plugins.txt.dmm.bak*"))
    }
    before_loadorder_backups = {
        p.name: p.read_bytes() for p in sorted(game_dir.glob("loadorder.txt.dmm.bak*"))
    }
    assert before_plugins_backups
    assert before_loadorder_backups

    uid3 = _create_mod_uid(db, plugin.domain_name, 1003)
    mod3_dir = staging_dir / uid3
    mod3_dir.mkdir()
    (mod3_dir / "Gamma.esp").write_bytes(_build_tes4_record(flags=0))
    mock_deploy_svc.get_ordered_mods.return_value = [
        {"mod_uid": uid1, "order_index": 1000, "tier": "BODY"},
        {"mod_uid": uid2, "order_index": 2000, "tier": "BODY"},
        {"mod_uid": uid3, "order_index": 3000, "tier": "BODY"},
    ]

    def _fail_save_revision(*_args: object, **_kwargs: object) -> None:
        raise OSError(errno.ENOSPC, "Simulated revision sidecar write failure")

    monkeypatch.setattr(sync_svc, "_save_revision_state", _fail_save_revision)

    with pytest.raises(OSError, match="Simulated revision sidecar write failure"):
        sync_svc.sync_plugins_txt(plugin)

    assert plugins_txt.read_bytes() == before_plugins
    assert loadorder_txt.read_bytes() == before_loadorder
    assert {
        p.name: p.read_bytes() for p in sorted(game_dir.glob("plugins.txt.dmm.bak*"))
    } == before_plugins_backups
    assert {
        p.name: p.read_bytes() for p in sorted(game_dir.glob("loadorder.txt.dmm.bak*"))
    } == before_loadorder_backups
