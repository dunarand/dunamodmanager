"""Fault injection for deployment manifests and load-order publication."""

import errno
import json
import os
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest

from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.models import DeploymentManifest, DeployOrderConfig
from dunamodmanager.core.services.bethesda import plugins_txt_service
from dunamodmanager.core.services.manifest import (
    ManifestEntry,
    ManifestStaleOperationError,
    TxtLinesManifestWriter,
)
from dunamodmanager.core.services.manifest.sync_service import ManifestSyncService
from tests.unit.core.test_bethesda_header_parser import _build_tes4_record


@pytest.fixture
def manifest_target(tmp_path: Path) -> tuple[Path, dict[Path, str]]:
    directory = tmp_path / "game"
    directory.mkdir()
    target = directory / "order.txt"
    snapshot = {target: "Unmanaged\n"}
    for suffix in ("", ".1", ".2"):
        snapshot[target.with_name(f"{target.name}.dmm.bak{suffix}")] = f"prior{suffix}\n"
    for path, content in snapshot.items():
        path.write_text(content)
    return target, snapshot


def _plugin(strategy: str, **options) -> BaseGamePlugin:
    return BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        deploy_order=DeployOrderConfig(enabled=True, strategy=strategy, **options),
    )


@pytest.mark.parametrize(
    "failing_sync", [1, 2, 3], ids=["new_manifest", "copied_backup", "rotation_journal"]
)
def test_disk_full_preserves_live_manifest_and_backup_slots(
    manifest_target, monkeypatch: pytest.MonkeyPatch, failing_sync: int
) -> None:
    target, previous = manifest_target
    real_sync = os.fsync
    calls = 0

    def fail_sync(fd):
        nonlocal calls
        calls += 1
        if calls == failing_sync:
            raise OSError(errno.ENOSPC, "disk full")
        real_sync(fd)

    monkeypatch.setattr(os, "fsync", fail_sync)
    with pytest.raises(OSError, match="disk full"):
        TxtLinesManifestWriter().write([], target, _plugin("text_lines"))
    assert {path: path.read_text() for path in target.parent.iterdir()} == previous


def test_generation_changed_during_preparation_leaves_backup_slots_alone(
    manifest_target, monkeypatch: pytest.MonkeyPatch
) -> None:
    target, previous = manifest_target
    writer = TxtLinesManifestWriter()
    plugin = _plugin("text_lines")
    later_entries = [ManifestEntry(mod_uid=str(uuid4()), name="New", folder_name="New")]
    real_sync = os.fsync

    def commit_newer_before_publish(fd):
        monkeypatch.setattr(os, "fsync", real_sync)
        real_sync(fd)
        writer.write(later_entries, target, plugin, generation=2, retention=0)

    monkeypatch.setattr(os, "fsync", commit_newer_before_publish)
    with pytest.raises(ManifestStaleOperationError):
        writer.write([], target, plugin, generation=1)
    previous[target] = "New\n"
    assert {path: path.read_text() for path in target.parent.iterdir()} == previous


@pytest.mark.parametrize("through_service", [True, False])
@pytest.mark.parametrize("error_type", [PermissionError, FileNotFoundError])
def test_reconcile_refuses_unreadable_external_content(
    manifest_target,
    monkeypatch: pytest.MonkeyPatch,
    through_service: bool,
    error_type: type[OSError],
) -> None:
    target, previous = manifest_target
    plugin = _plugin("text_lines", output_file=str(target), backup_retention=0)
    real_read = Path.read_text
    failure = error_type("manifest unreadable")

    def deny_target(path, *args, **kwargs):
        if path == target:
            raise failure
        return real_read(path, *args, **kwargs)

    with monkeypatch.context() as fault:
        fault.setattr(Path, "read_text", deny_target)
        if through_service:
            service = ManifestSyncService(db=None, deploy_order_service=Mock())
            fault.setattr(service, "build_manifest_entries", lambda *args, **kwargs: [])
            assert service.sync_manifest(plugin, allow_empty=True) is False
            assert service.last_error is failure
        else:
            with pytest.raises(error_type, match="manifest unreadable"):
                TxtLinesManifestWriter().write([], target, plugin, retention=0, reconcile=True)
    assert {path: path.read_text() for path in target.parent.iterdir()} == previous


def test_deployment_manifest_sync_failure_keeps_existing_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / ".dmm_manifest.json"
    mod_uid = str(uuid4())
    DeploymentManifest(mod_uid, "old").save(path)

    def fail_sync(fd):
        raise OSError(errno.ENOSPC, f"Disk full syncing descriptor {fd}")

    monkeypatch.setattr(os, "fsync", fail_sync)
    with pytest.raises(OSError, match="Disk full"):
        DeploymentManifest(mod_uid, "new").save(path)
    assert json.loads(path.read_text())["file_name"] == "old"


def test_discovery_walks_staging_when_manifest_is_corrupt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    mod_uid = str(uuid4())
    staging_dir = tmp_path / "staging" / mod_uid
    staging_dir.mkdir(parents=True)
    (staging_dir / "SyntheticMod.esp").write_bytes(_build_tes4_record())
    manifest = staging_dir / ".dmm_manifest.json"
    manifest.write_bytes(b'{"incomplete":')
    plugin = _plugin("plugins_txt")
    plugin.deployment_root = tmp_path / "game"
    (plugin.deployment_root / "Data").mkdir(parents=True)
    service = plugins_txt_service.PluginsTxtSyncService(
        db=None,
        deploy_order_service=Mock(
            get_ordered_mods=Mock(return_value=[{"mod_uid": mod_uid}]),
            get_enabled_staging_dirs=Mock(return_value=[staging_dir]),
        ),
    )
    monkeypatch.setattr(plugins_txt_service, "build_staging_index", lambda _: {})
    discovered = service.discover_active_plugins(plugin, profile_id="test_profile")
    assert [(p["filename"], p["mod_uid"], p["enabled"]) for p in discovered] == [
        ("SyntheticMod.esp", mod_uid, True)
    ]
    assert "Scanning staging without a readable manifest" in caplog.text
    assert manifest.read_bytes() == b'{"incomplete":'
    DeploymentManifest(mod_uid, "archive").save(manifest)
    assert service.discover_active_plugins(plugin, profile_id="test_profile") == []


@pytest.mark.parametrize("atomic_failure", [False, True])
def test_rollback_failure_persists_recovery_ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, atomic_failure: bool
) -> None:
    target = tmp_path / "plugins.txt"
    target.write_text("Original.esp\n")
    plugin = _plugin("plugins_txt", plugins_txt_path=str(target), backup_retention=0)
    db = SimpleNamespace(deploy_order=Mock())
    db.deploy_order.get_plugin_load_orders.return_value = []
    db.deploy_order.set_plugin_load_orders.side_effect = OSError(errno.EIO, "database failed")
    service = plugins_txt_service.PluginsTxtSyncService(db=db)
    monkeypatch.setattr(service, "discover_active_plugins", lambda *args, **kwargs: [])
    real_atomic_write_bytes = plugins_txt_service.atomic_write_bytes

    def fail_restore_bytes(path, data, *args, **kwargs):
        if Path(path) == target:
            raise PermissionError("restore denied")
        return real_atomic_write_bytes(path, data, *args, **kwargs)

    monkeypatch.setattr(plugins_txt_service, "atomic_write_bytes", fail_restore_bytes)
    atomic_write = plugins_txt_service.atomic_write_text
    if atomic_failure:
        atomic_write = Mock(side_effect=OSError(errno.ENOSPC, "temporary write failed"))
    monkeypatch.setattr(plugins_txt_service, "atomic_write_text", atomic_write)
    sync = os.fsync
    file_syncs = []

    def record_file_sync(fd):
        if stat.S_ISREG(os.fstat(fd).st_mode):
            file_syncs.append(os.fstat(fd).st_ino)
        sync(fd)

    monkeypatch.setattr(os, "fsync", record_file_sync)
    with pytest.raises(RuntimeError, match="recovery ledger retained"):
        service.sync_plugins_txt(plugin, profile_id="test_profile")
    (ledger,) = tmp_path.glob(".dmm_bethesda_recovery_*.json")
    assert ledger.stat().st_ino in file_syncs
    data = json.loads(ledger.read_text())
    assert data["failed_targets"] == [str(target)]
    assert data["errors"] == ["restore denied"]


def _run_child_interrupted_write(target: Path, retention: int, interrupt_point: str) -> None:
    script = """
import os
import sys
from pathlib import Path
from unittest.mock import patch
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.models import DeployOrderConfig
from dunamodmanager.core.services.manifest import ManifestEntry, TxtLinesManifestWriter
from dunamodmanager.core.utils.fs import exchange_paths

target = Path(sys.argv[1])
retention = int(sys.argv[2])
point = sys.argv[3]

plugin = BaseGamePlugin(
    game_id="test_game",
    domain_name="test_game",
    display_name="Test Game",
    deploy_order=DeployOrderConfig(enabled=True, strategy="text_lines"),
)
entries = [ManifestEntry(mod_uid="m1", name="New", folder_name="New", enabled=True)]
writer = TxtLinesManifestWriter()
real_replace = os.replace

def interrupt_base_exchange(src, dst):
    if Path(dst) == target and point == "before_target_replace":
        os._exit(99)
    exchange_paths(src, dst)
    if Path(dst) == target and point == "after_target_replace":
        os._exit(99)

def interrupt_mid_rotation(src, dst):
    real_replace(src, dst)
    if Path(dst).name.endswith(".dmm.bak.1"):
        os._exit(99)

if point in ("before_target_replace", "after_target_replace"):
    with patch(
        "dunamodmanager.core.services.manifest.base.exchange_paths",
        side_effect=interrupt_base_exchange,
    ):
        writer.write(entries, target, plugin, retention=retention)
elif point == "mid_backup_rotation":
    with patch(
        "dunamodmanager.core.utils.atomic_io.os.replace",
        side_effect=interrupt_mid_rotation,
    ):
        writer.write(entries, target, plugin, retention=retention)
else:
    raise AssertionError(f"Unknown interrupt point: {point}")
"""
    proc = subprocess.run(
        [sys.executable, "-c", script, str(target), str(retention), interrupt_point],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 99, f"Expected exit 99, got {proc.returncode}: {proc.stderr}"


def _reconcile_in_fresh_process(target: Path) -> bool:
    script = """
import sys
from pathlib import Path
from dunamodmanager.core.utils.atomic_io import reconcile_file_backups

changed = reconcile_file_backups(Path(sys.argv[1]))
print("reconciled" if changed else "unchanged")
"""
    proc = subprocess.run(
        [sys.executable, "-c", script, str(target)],
        capture_output=True,
        text=True,
        timeout=15,
        check=True,
    )
    return proc.stdout.strip() == "reconciled"


def _read_dir_files(directory: Path) -> dict[str, str]:
    return {path.name: path.read_text(encoding="utf-8") for path in directory.iterdir()}


@pytest.mark.parametrize(
    ("retention", "initial_backups"),
    [
        (1, {"order.txt.dmm.bak": "Older\n"}),
        (2, {"order.txt.dmm.bak": "Prev\n", "order.txt.dmm.bak.1": "Older\n"}),
    ],
)
@pytest.mark.parametrize("interrupt_point", ["before_target_replace", "after_target_replace"])
def test_interrupted_manifest_write_keeps_backup_history_recoverable(
    tmp_path: Path,
    retention: int,
    initial_backups: dict[str, str],
    interrupt_point: str,
) -> None:
    directory = tmp_path / "game"
    directory.mkdir()
    target = directory / "order.txt"
    target.write_text("Current\n", encoding="utf-8")
    for name, content in initial_backups.items():
        (directory / name).write_text(content, encoding="utf-8")

    _run_child_interrupted_write(target, retention, interrupt_point)

    # Even prior to reconciliation, no older backup generation has been overwritten.
    for name, content in initial_backups.items():
        assert (directory / name).read_text(encoding="utf-8") == content

    assert _reconcile_in_fresh_process(target) is True

    if interrupt_point == "before_target_replace":
        expected = {"order.txt": "Current\n", **initial_backups}
    elif retention == 1:
        expected = {"order.txt": "New\n", "order.txt.dmm.bak": "Current\n"}
    else:
        expected = {
            "order.txt": "New\n",
            "order.txt.dmm.bak": "Current\n",
            "order.txt.dmm.bak.1": "Prev\n",
        }

    assert _read_dir_files(directory) == expected


def test_interrupted_mid_backup_rotation_recovers_full_history(tmp_path: Path) -> None:
    directory = tmp_path / "game"
    directory.mkdir()
    target = directory / "order.txt"
    target.write_text("Current\n", encoding="utf-8")
    (directory / "order.txt.dmm.bak").write_text("Prev\n", encoding="utf-8")
    (directory / "order.txt.dmm.bak.1").write_text("Older\n", encoding="utf-8")

    _run_child_interrupted_write(target, retention=2, interrupt_point="mid_backup_rotation")
    assert _reconcile_in_fresh_process(target) is True

    assert _read_dir_files(directory) == {
        "order.txt": "New\n",
        "order.txt.dmm.bak": "Current\n",
        "order.txt.dmm.bak.1": "Prev\n",
    }


def test_next_manifest_write_reconciles_interrupted_rotation_automatically(
    tmp_path: Path,
) -> None:
    directory = tmp_path / "game"
    directory.mkdir()
    target = directory / "order.txt"
    target.write_text("Current\n", encoding="utf-8")
    (directory / "order.txt.dmm.bak").write_text("Prev\n", encoding="utf-8")
    (directory / "order.txt.dmm.bak.1").write_text("Older\n", encoding="utf-8")

    _run_child_interrupted_write(target, retention=2, interrupt_point="after_target_replace")

    TxtLinesManifestWriter().write(
        [ManifestEntry(mod_uid="m2", name="Latest", folder_name="Latest", enabled=True)],
        target,
        _plugin("text_lines"),
        retention=2,
    )

    assert _read_dir_files(directory) == {
        "order.txt": "Latest\n",
        "order.txt.dmm.bak": "New\n",
        "order.txt.dmm.bak.1": "Current\n",
    }
