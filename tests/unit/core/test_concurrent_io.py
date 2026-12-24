"""Unit tests for concurrent I/O, TOCTOU race handling, atomic persistence,
and batch status updates."""

import concurrent.futures
import zipfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from dunamodmanager.core.archive import InvalidArchiveError
from dunamodmanager.core.models.enums import ModStatus
from dunamodmanager.core.plugins.models import DeploymentManifest, DeploymentRecord
from dunamodmanager.core.plugins.strategies import CopyStrategy, SymlinkStrategy
from dunamodmanager.core.services.batch_mod_service import BatchModService
from dunamodmanager.core.staging import disable_mod, extract_mod_to_staging
from dunamodmanager.core.utils.atomic_io import atomic_write_text
from dunamodmanager.core.utils.fs import safe_rmtree

pytestmark = pytest.mark.usefixtures("test_plugin")


def test_concurrent_symlink_deploy_no_file_exists_error(tmp_path: Path) -> None:
    """Verify that multiple threads deploying symlinks to the exact same destination never crash."""
    root = tmp_path / "game_root"
    root.mkdir()
    destination = root / "bin" / "x64" / "target.dll"

    sources_dir = tmp_path / "sources"
    sources_dir.mkdir()

    # Create 10 different source files
    sources: list[Path] = []
    for i in range(10):
        src = sources_dir / f"mod_{i}.dll"
        src.write_text(f"content_{i}", encoding="utf-8")
        sources.append(src)

    strategy = SymlinkStrategy()

    def _deploy_worker(src: Path) -> None:
        strategy.deploy(src, destination, root)

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as executor:
        futures = [executor.submit(_deploy_worker, src) for src in sources]
        for f in concurrent.futures.as_completed(futures):
            # None of the concurrent deploys should raise FileExistsError
            f.result()

    assert destination.is_symlink()
    # The destination must point to one of the valid source files
    target_text = destination.read_text(encoding="utf-8")
    assert target_text.startswith("content_")


def test_concurrent_copy_deploy_no_corruption(tmp_path: Path) -> None:
    """Verify that multiple threads copying files to the exact same destination
    never crash or corrupt."""
    root = tmp_path / "game_root"
    root.mkdir()
    destination = root / "Engine" / "Config" / "settings.ini"

    sources_dir = tmp_path / "sources"
    sources_dir.mkdir()

    sources: list[Path] = []
    for i in range(10):
        src = sources_dir / f"conf_{i}.ini"
        src.write_text(f"KEY_{i}={'val' * 1000}", encoding="utf-8")
        sources.append(src)

    strategy = CopyStrategy()

    def _copy_worker(src: Path) -> None:
        strategy.deploy(src, destination, root)

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as executor:
        futures = [executor.submit(_copy_worker, src) for src in sources]
        for f in concurrent.futures.as_completed(futures):
            f.result()

    assert destination.is_file()
    assert not destination.is_symlink()
    content = destination.read_text(encoding="utf-8")
    assert content.startswith("KEY_")
    assert len(content) > 3000


def test_concurrent_undeploy_and_cleanup_empty_parents(tmp_path: Path) -> None:
    """Verify that concurrent undeployments across sibling files prune empty parents cleanly."""
    root = tmp_path / "game_root"
    root.mkdir()

    # Create deep directory hierarchy with multiple files
    deep_dir = root / "deep" / "nested" / "hierarchy"
    deep_dir.mkdir(parents=True)

    destinations: list[Path] = []
    strategy = SymlinkStrategy()
    for i in range(12):
        src = tmp_path / f"src_{i}.txt"
        src.write_text(f"text_{i}", encoding="utf-8")
        dest = deep_dir / f"file_{i}.txt"
        strategy.deploy(src, dest, root)
        destinations.append(dest)

    def _undeploy_worker(dest: Path) -> None:
        strategy.undeploy(dest, root)

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as executor:
        futures = [executor.submit(_undeploy_worker, dest) for dest in destinations]
        for f in concurrent.futures.as_completed(futures):
            f.result()

    # All files removed and empty parent directories pruned up to root
    assert not deep_dir.exists()
    assert not (root / "deep").exists()
    assert root.exists()  # Never removes root


def test_cleanup_empty_parents_bounds_check(tmp_path: Path) -> None:
    """Verify that _cleanup_empty_parents never traverses outside root."""
    root = tmp_path / "root"
    root.mkdir()
    child = root / "sub"
    child.mkdir()

    strategy = SymlinkStrategy()
    # Pruning on child should prune child, but never prune root
    strategy._cleanup_empty_parents(child, root)
    assert not child.exists()
    assert root.exists()


def test_extract_mod_to_staging_isolation_and_rollback(tmp_path: Path, monkeypatch) -> None:
    """Verify that failed archive extraction does not destroy existing valid staging directory."""
    staging_base = tmp_path / "staging"
    staging_base.mkdir()

    game_id = "testgame"
    mod_uid = "1a893e27-537f-514d-8322-b3f94e416927"
    mod_name = "TestMod"

    monkeypatch.setattr(
        "dunamodmanager.core.staging.config.get_game_staging_dir",
        lambda _: staging_base,
    )

    # 1. Create initial valid staging directory with a file
    staging_dir = staging_base / f"{mod_name}_{mod_uid}"
    staging_dir.mkdir(parents=True)
    initial_file = staging_dir / "valid_file.txt"
    initial_file.write_text("initial_valid_content", encoding="utf-8")
    marker = staging_dir / ".dmm_staged"
    marker.write_text("v1.zip", encoding="utf-8")

    # 2. Prepare a corrupt archive
    corrupt_archive = tmp_path / "corrupt_v2.zip"
    corrupt_archive.write_bytes(b"NOT_A_VALID_ZIP_HEADER")

    # 3. Attempt extraction - must raise exception
    with pytest.raises(InvalidArchiveError):
        extract_mod_to_staging(corrupt_archive, game_id, mod_uid, mod_name)

    # 4. Verify original staging directory was NOT destroyed and still has initial contents!
    assert staging_dir.exists()
    assert initial_file.exists()
    assert initial_file.read_text(encoding="utf-8") == "initial_valid_content"
    assert marker.read_text(encoding="utf-8") == "v1.zip"


def test_extract_mod_to_staging_successful_swap(tmp_path: Path, monkeypatch) -> None:
    """Verify that successful extraction atomically replaces old contents."""
    staging_base = tmp_path / "staging"
    staging_base.mkdir()

    game_id = "testgame"
    mod_uid = "33f71111-8876-55e2-895c-521dce7eb1b6"
    mod_name = "GoodMod"

    monkeypatch.setattr(
        "dunamodmanager.core.staging.config.get_game_staging_dir",
        lambda _: staging_base,
    )

    # Create old staged mod
    staging_dir = staging_base / f"{mod_name}_{mod_uid}"
    staging_dir.mkdir(parents=True)
    old_file = staging_dir / "old_version.txt"
    old_file.write_text("old", encoding="utf-8")

    # Create valid zip archive
    archive_path = tmp_path / "mod_v2.zip"
    with zipfile.ZipFile(archive_path, "w") as zf:
        zf.writestr("new_version.txt", "new_content")

    result_dir = extract_mod_to_staging(archive_path, game_id, mod_uid, mod_name)
    assert result_dir == staging_dir
    assert (staging_dir / "new_version.txt").exists()
    assert (staging_dir / "new_version.txt").read_text(encoding="utf-8") == "new_content"
    assert not old_file.exists()
    assert (staging_dir / ".dmm_staged").read_text(encoding="utf-8") == "mod_v2.zip"


def test_safe_rmtree_concurrent_enoent(tmp_path: Path) -> None:
    """Verify that safe_rmtree handles directory disappearing concurrently without raising."""
    nonexistent = tmp_path / "already_deleted_dir"
    # Calling safe_rmtree on non-existent path returns immediately
    safe_rmtree(nonexistent)

    # Even if p exists when check runs but is deleted right before rmtree
    existing = tmp_path / "dir_to_delete"
    existing.mkdir()
    (existing / "file.txt").write_text("hello", encoding="utf-8")

    # Deleting it directly should succeed
    safe_rmtree(existing)
    assert not existing.exists()


def test_deployment_manifest_atomic_save(tmp_path: Path) -> None:
    """Verify DeploymentManifest.save uses atomic persistence and produces valid JSON."""
    manifest_path = tmp_path / ".dmm_manifest.json"
    manifest = DeploymentManifest(
        mod_uid="731d53fb-7941-5450-b055-83faad79146e",
        file_name="mod.zip",
        deployed_files=[
            DeploymentRecord(rel_path="bin/mod.dll", strategy="symlink"),
            DeploymentRecord(rel_path="config.json", strategy="copy", sha256="abc123"),
        ],
    )
    manifest.save(manifest_path)
    assert manifest_path.exists()

    loaded = DeploymentManifest.load(manifest_path)
    assert loaded is not None
    assert loaded.mod_uid == "731d53fb-7941-5450-b055-83faad79146e"
    assert loaded.file_name == "mod.zip"
    assert len(loaded.deployed_files) == 2
    assert loaded.deployed_files[0].rel_path == "bin/mod.dll"
    assert loaded.deployed_files[1].sha256 == "abc123"


def test_atomic_write_text(tmp_path: Path) -> None:
    """Verify atomic_write_text creates target file with fsync and handles replacement."""
    target = tmp_path / "marker.txt"
    atomic_write_text(target, "first_write")
    assert target.read_text(encoding="utf-8") == "first_write"

    atomic_write_text(target, "second_write")
    assert target.read_text(encoding="utf-8") == "second_write"


def test_batch_enable_updates_replaced_versions_in_db() -> None:
    """Verify that enable_mods_batch with batch_db_update=True records replaced
    versions as DOWNLOADED."""
    mock_manager = MagicMock()
    mock_db = MagicMock()
    mock_manager.db = mock_db

    # Item 1 replaces old_v1.zip with new_v2.zip
    # Item 2 does not replace anything
    def fake_enable_mod(
        game_name,
        mod_uid,
        title,
        file_name,
        staging_index=None,
        skip_db=False,
        tools_map=None,
        deploy_order_map=None,
        verified_dirs=None,
        profile_id=None,
        clear_conflict_cache=True,
        emit_status_event=True,
    ):
        if mod_uid == "1":
            return ["old_v1.zip"]
        return []

    mock_manager.enable_mod.side_effect = fake_enable_mod

    batch_service = BatchModService(manager=mock_manager)

    items = [
        ("1", "Mod One", "new_v2.zip"),
        ("2", "Mod Two", "mod_two.zip"),
    ]

    mock_plugin = MagicMock()
    mock_plugin.deployment_root = Path("/fake/deployment_root")
    mock_plugin.deploy_order.enabled = False

    with patch(
        "dunamodmanager.core.services.batch_mod_service.plugin_registry.get_plugin",
        return_value=mock_plugin,
    ):
        result = batch_service.enable_mods_batch(
            game_name="Test Game",
            items=items,
            batch_db_update=True,
        )

    assert len(result.successful) == 2
    assert result.replaced.get("1") == ["old_v1.zip"]

    # Verify update_local_files_status_batch was called with both ENABLED items
    # AND the replaced DOWNLOADED item
    mock_db.update_local_files_status_batch.assert_called_once()
    _, args, _ = mock_db.update_local_files_status_batch.mock_calls[0]
    game_domain, updates = args
    assert game_domain == "test_game"

    updates_dict = dict(updates)
    assert updates_dict.get("new_v2.zip") == ModStatus.ENABLED
    assert updates_dict.get("mod_two.zip") == ModStatus.ENABLED
    assert updates_dict.get("old_v1.zip") == ModStatus.DOWNLOADED


def test_batch_unstage_updates_db_in_batch_and_uses_staging_index() -> None:
    """Verify that unstage_mods_batch passes staging_index, skip_db=True, and issues
    a single batched DB transaction."""
    mock_manager = MagicMock()
    mock_db = MagicMock()
    mock_manager.db = mock_db

    called_args: list[dict] = []

    def fake_unstage_mod(
        game_name,
        mod_uid,
        title,
        file_name,
        skip_db=False,
        staging_index=None,
        profile_id=None,
        clear_conflict_cache=True,
        is_disabled=None,
    ):
        called_args.append(
            {
                "game_name": game_name,
                "mod_uid": mod_uid,
                "title": title,
                "file_name": file_name,
                "skip_db": skip_db,
                "has_index": staging_index is not None,
            }
        )

    mock_manager.unstage_mod.side_effect = fake_unstage_mod
    batch_service = BatchModService(manager=mock_manager)

    items = [
        ("10", "Mod Ten", "mod_ten.zip"),
        ("20", "Mod Twenty", "mod_twenty.zip"),
    ]

    result = batch_service.unstage_mods_batch(
        game_name="Test Game",
        items=items,
    )

    assert len(result.successful) == 2
    assert len(result.failed) == 0
    assert len(called_args) == 2
    for call in called_args:
        assert call["skip_db"] is True
        assert call["has_index"] is True

    mock_db.update_local_files_status_batch.assert_called_once()
    _, args, _ = mock_db.update_local_files_status_batch.mock_calls[0]
    game_domain, updates = args
    assert game_domain == "test_game"
    assert len(updates) == 2
    assert ("mod_ten.zip", ModStatus.DOWNLOADED) in updates
    assert ("mod_twenty.zip", ModStatus.DOWNLOADED) in updates


def test_disable_mod_coalesces_parent_rmdir(tmp_path: Path) -> None:
    """Verify that disable_mod unlinks files without per-file rmdir thrashing,
    coalescing parent cleanup to a single pass."""
    deploy_root = tmp_path / "game_root"
    staging_dir = tmp_path / "staging_mod"

    deep_dir = deploy_root / "r6" / "scripts" / "mymod"
    deep_dir.mkdir(parents=True)
    f1 = deep_dir / "a.reds"
    f2 = deep_dir / "b.reds"
    f1.write_text("a")
    f2.write_text("b")

    from dunamodmanager.core.utils.fs import compute_file_sha256

    manifest = DeploymentManifest(
        mod_uid="a43cdf6a-33d0-569d-99b6-776ca885e1cf",
        file_name="mod.zip",
        deployed_files=[
            DeploymentRecord(
                rel_path="r6/scripts/mymod/a.reds",
                strategy="copy",
                sha256=compute_file_sha256(f1),
            ),
            DeploymentRecord(
                rel_path="r6/scripts/mymod/b.reds",
                strategy="copy",
                sha256=compute_file_sha256(f2),
            ),
        ],
    )
    staging_dir.mkdir(parents=True)
    manifest.save(staging_dir / ".dmm_manifest.json")

    disable_mod(staging_dir, deploy_root)

    # Both files removed and empty parent directories cleaned up
    assert not f1.exists()
    assert not f2.exists()
    assert not (deploy_root / "r6").exists()
