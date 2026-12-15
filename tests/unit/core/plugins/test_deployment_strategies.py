import errno
import os
import shutil
import stat
from pathlib import Path
from typing import BinaryIO

import pytest

from dunamodmanager.core.plugins.models import (
    DeploymentManifest,
    DeploymentRecord,
)
from dunamodmanager.core.plugins.strategies import (
    CopyStrategy,
    DeploymentStrategy,
    HardlinkStrategy,
    IgnoreStrategy,
    SymlinkStrategy,
    compute_file_sha256,
)


def test_symlink_strategy_deploy_and_undeploy(tmp_path: Path) -> None:
    root = tmp_path / "game_root"
    staging = tmp_path / "staging_root"
    root.mkdir()
    staging.mkdir()

    source = staging / "archive" / "mod.archive"
    source.parent.mkdir(parents=True)
    source.write_text("archive bytes")

    dest = root / "archive" / "mod.archive"

    strat = SymlinkStrategy()
    strat.deploy(source, dest, root)

    assert dest.is_symlink()
    assert dest.read_text() == "archive bytes"

    # Undeploy
    strat.undeploy(dest, root)
    assert not dest.exists()
    # Empty parent directory should be cleaned up
    assert not (root / "archive").exists()


def test_copy_strategy_deploy_and_undeploy(tmp_path: Path) -> None:
    root = tmp_path / "game_root"
    staging = tmp_path / "staging_root"
    root.mkdir()
    staging.mkdir()

    source = staging / "mods" / "scripts" / "sample.lua"
    source.parent.mkdir(parents=True)
    source.write_text("print('hello lua')")

    dest = root / "mods" / "scripts" / "sample.lua"

    strat = CopyStrategy()
    strat.deploy(source, dest, root)

    assert dest.exists()
    assert not dest.is_symlink()  # Physically copied
    assert dest.read_text() == "print('hello lua')"

    sha = compute_file_sha256(source)
    assert len(sha) == 64

    # Undeploy
    strat.undeploy(dest, root)
    assert not dest.exists()
    # Parents should be cleaned up
    assert not (root / "mods" / "scripts").exists()


def test_strategies_undeploy_already_removed_file_is_safe(tmp_path: Path) -> None:
    """Verify that calling undeploy on a nonexistent or already-removed file does not raise."""
    root = tmp_path / "game_root"
    root.mkdir()
    nonexistent = root / "mods" / "config" / "gone.yaml"

    sym_strat = SymlinkStrategy()
    sym_strat.undeploy(nonexistent, root)
    assert not nonexistent.exists()

    copy_strat = CopyStrategy()
    copy_strat.undeploy(nonexistent, root)
    assert not nonexistent.exists()


def test_ignore_strategy(tmp_path: Path) -> None:
    root = tmp_path / "game_root"
    staging = tmp_path / "staging_root"
    root.mkdir()
    staging.mkdir()

    source = staging / "codes.txt"
    source.write_text("item codes")
    dest = root / "codes.txt"

    strat = IgnoreStrategy()
    strat.deploy(source, dest, root)

    # Must NOT create destination file
    assert not dest.exists()

    strat.undeploy(dest, root)
    assert not dest.exists()


def test_strategy_outside_root_raises(tmp_path: Path) -> None:
    root = tmp_path / "game_root"
    outside = tmp_path / "outside_dir"
    staging = tmp_path / "staging_root"
    root.mkdir()
    outside.mkdir()
    staging.mkdir()

    source = staging / "test.txt"
    source.write_text("data")
    dest = outside / "test.txt"

    with pytest.raises(ValueError, match="outside root"):
        SymlinkStrategy().deploy(source, dest, root)

    with pytest.raises(ValueError, match="outside root"):
        CopyStrategy().deploy(source, dest, root)


def test_deployment_manifest_roundtrip(tmp_path: Path) -> None:
    manifest = DeploymentManifest(
        mod_uid="a43cdf6a-33d0-569d-99b6-776ca885e1cf",
        file_name="mod.zip",
        deployed_files=[
            DeploymentRecord(rel_path="bin/init.lua", strategy="copy", sha256="abc"),
            DeploymentRecord(rel_path="archive/pc/m.archive", strategy="symlink"),
        ],
    )

    manifest_path = tmp_path / ".dmm_manifest.json"
    manifest.save(manifest_path)

    loaded = DeploymentManifest.load(manifest_path)
    assert loaded is not None
    assert loaded.mod_uid == "a43cdf6a-33d0-569d-99b6-776ca885e1cf"
    assert loaded.file_name == "mod.zip"
    assert len(loaded.deployed_files) == 2
    assert loaded.deployed_files[0].strategy == "copy"
    assert loaded.deployed_files[1].strategy == "symlink"


def test_hardlink_strategy_deploy_and_undeploy(tmp_path: Path) -> None:
    root = tmp_path / "game_root"
    staging = tmp_path / "staging_root"
    root.mkdir()
    staging.mkdir()

    source = staging / "bin" / "script.lua"
    source.parent.mkdir(parents=True)
    source.write_text("initial lua code")

    dest = root / "bin" / "script.lua"

    strat = HardlinkStrategy()
    strat.deploy(source, dest, root)

    assert dest.exists()
    assert not dest.is_symlink()
    assert dest.read_text() == "initial lua code"
    # Verify inode equality
    assert dest.stat().st_ino == source.stat().st_ino
    assert dest.stat().st_dev == source.stat().st_dev

    # In-place write to deployed file should mutate staging (shared inode)
    dest.write_text("mutated by game")
    assert source.read_text() == "mutated by game"

    # Undeploy
    strat.undeploy(dest, root)
    assert not dest.exists()
    # Staging file remains intact with mutations
    assert source.exists()
    assert source.read_text() == "mutated by game"
    # Empty parent directory cleaned up in game directory
    assert not (root / "bin").exists()


def test_hardlink_strategy_exdev_handling(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "game_root"
    staging = tmp_path / "staging_root"
    root.mkdir()
    staging.mkdir()

    source = staging / "file.txt"
    source.write_text("hello")
    dest = root / "file.txt"

    def _mock_link(src: Path, dst: Path) -> None:
        raise OSError(errno.EXDEV, "Invalid cross-device link")

    monkeypatch.setattr(os, "link", _mock_link)

    strat = HardlinkStrategy()
    with pytest.raises(OSError) as exc_info:
        strat.deploy(source, dest, root)
    assert exc_info.value.errno == errno.EXDEV


@pytest.mark.parametrize("strategy_type", [CopyStrategy, SymlinkStrategy, HardlinkStrategy])
@pytest.mark.parametrize("symbolic_collision", [True, False], ids=["symlink", "hardlink"])
def test_deployment_collision_failed_publication_and_retry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    strategy_type: type[DeploymentStrategy],
    symbolic_collision: bool,
) -> None:
    root = tmp_path / "game"
    root.mkdir()
    source = tmp_path / "source"
    source.write_bytes(b"new deployment")
    previous = tmp_path / "previous"
    previous.write_bytes(b"prior deployment")
    destination = root / "asset.bin"
    destination.symlink_to(previous)
    referent = tmp_path / "unrelated"
    referent.write_bytes(b"unrelated data")

    collision = None
    collision_inode = None
    real_open = os.open
    real_link = os.link
    real_symlink = os.symlink

    def occupy_first_candidate(candidate: Path) -> None:
        nonlocal collision, collision_inode
        if collision is not None or candidate.parent != root or candidate == destination:
            return
        collision = candidate
        if symbolic_collision:
            real_symlink(referent, candidate)
        else:
            real_link(referent, candidate)
        collision_inode = candidate.lstat().st_ino

    def open_with_collision(path: str, flags: int, mode: int = 0o777) -> int:
        if flags & os.O_CREAT:
            occupy_first_candidate(Path(path))
        return real_open(path, flags, mode)

    def link_with_collision(target: Path, name: Path) -> None:
        occupy_first_candidate(name)
        real_link(target, name)

    def symlink_with_collision(target: Path, name: Path) -> None:
        occupy_first_candidate(name)
        real_symlink(target, name)

    def deny_publication(candidate: Path, target: Path) -> None:
        assert candidate != collision
        assert candidate.read_bytes() == b"new deployment"
        assert target == destination and target.readlink() == previous
        assert target.read_bytes() == b"prior deployment"
        raise PermissionError(errno.EACCES, "publication denied")

    def assert_unrelated_entry_preserved() -> None:
        assert collision is not None
        assert set(root.iterdir()) == {destination, collision}
        assert collision.lstat().st_ino == collision_inode
        assert collision.is_symlink() == symbolic_collision
        assert collision.samefile(referent)
        assert collision.read_bytes() == referent.read_bytes() == b"unrelated data"
        assert previous.read_bytes() == b"prior deployment"

    strategy = strategy_type()
    with monkeypatch.context() as attempt:
        attempt.setattr(os, "open", open_with_collision)
        attempt.setattr(os, "link", link_with_collision)
        attempt.setattr(os, "symlink", symlink_with_collision)
        attempt.setattr(os, "replace", deny_publication)
        with pytest.raises(PermissionError) as exc_info:
            strategy.deploy(source, destination, root)

    assert exc_info.value.errno == errno.EACCES
    assert destination.readlink() == previous
    assert_unrelated_entry_preserved()

    strategy.deploy(source, destination, root)

    assert destination.read_bytes() == b"new deployment"
    assert destination.is_symlink() == (strategy_type is SymlinkStrategy)
    assert destination.samefile(source) == (strategy_type is not CopyStrategy)
    assert_unrelated_entry_preserved()


def test_failed_copy_discards_partial_output_and_retry_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "game"
    root.mkdir()
    source = tmp_path / "source"
    source.write_bytes(b"replacement data")
    destination = root / "asset.bin"
    destination.write_bytes(b"original data")

    def incomplete_copy(input_file: BinaryIO, output: BinaryIO) -> None:
        output.write(input_file.read(3))
        raise OSError(errno.ENOSPC, "disk full")

    strategy = CopyStrategy()
    with monkeypatch.context() as attempt:
        attempt.setattr(shutil, "copyfileobj", incomplete_copy)
        with pytest.raises(OSError) as exc_info:
            strategy.deploy(source, destination, root)

    assert exc_info.value.errno == errno.ENOSPC
    assert set(root.iterdir()) == {destination}
    assert destination.read_bytes() == b"original data"

    strategy.deploy(source, destination, root)
    assert set(root.iterdir()) == {destination}
    assert destination.read_bytes() == b"replacement data"


def test_copy_preserves_unrelated_entry_if_temporary_name_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "game"
    root.mkdir()
    source = tmp_path / "source"
    source.write_bytes(b"replacement data")
    source.chmod(0o640)
    destination = root / "asset.bin"
    destination.write_bytes(b"original data")
    referent = tmp_path / "unrelated"
    referent.write_bytes(b"unrelated data")
    referent.chmod(0o600)
    candidate = None
    real_copy = shutil.copyfileobj

    def copy_during_name_change(input_file: BinaryIO, output: BinaryIO) -> None:
        nonlocal candidate
        candidate = Path(output.name)
        candidate.unlink()
        candidate.symlink_to(referent)
        real_copy(input_file, output)

    with monkeypatch.context() as attempt:
        attempt.setattr(shutil, "copyfileobj", copy_during_name_change)
        with pytest.raises(OSError) as exc_info:
            CopyStrategy().deploy(source, destination, root)

    assert exc_info.value.errno == errno.ESTALE
    assert candidate is not None
    assert candidate.readlink() == referent
    assert referent.read_bytes() == b"unrelated data"
    assert stat.S_IMODE(referent.stat().st_mode) == 0o600
    assert destination.read_bytes() == b"original data"


def test_copy_preserves_permissions_and_timestamps(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.write_bytes(b"replacement data")
    source.chmod(0o640)
    os.utime(source, ns=(1_600_000_000_123_456_789, 1_590_000_000_123_456_789))
    destination = tmp_path / "game" / "asset.bin"

    CopyStrategy().deploy(source, destination, destination.parent)

    actual = destination.stat()
    expected = source.stat()
    assert stat.S_IMODE(actual.st_mode) == stat.S_IMODE(expected.st_mode)
    assert actual.st_atime_ns == expected.st_atime_ns
    assert actual.st_mtime_ns == expected.st_mtime_ns


def test_copy_preserves_extended_attributes(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.write_bytes(b"replacement data")
    try:
        os.setxattr(source, "user.test_metadata", b"file metadata")
    except OSError as err:
        if err.errno == errno.ENOTSUP:
            pytest.skip("Test filesystem does not support extended attributes")
        raise
    destination = tmp_path / "game" / "asset.bin"

    CopyStrategy().deploy(source, destination, destination.parent)

    assert os.getxattr(destination, "user.test_metadata") == b"file metadata"


def test_hardlink_strategy_directory_collision(tmp_path: Path) -> None:
    root = tmp_path / "game_root"
    staging = tmp_path / "staging_root"
    root.mkdir()
    staging.mkdir()

    source = staging / "data"
    source.write_text("file content")

    # Directory exists where file should be placed
    dest = root / "data"
    dest.mkdir()

    strat = HardlinkStrategy()
    with pytest.raises(IsADirectoryError):
        strat.deploy(source, dest, root)


def test_verified_dirs_optimization_and_security(tmp_path: Path) -> None:
    root = tmp_path / "game_root"
    staging = tmp_path / "staging_root"
    outside = tmp_path / "outside_root"
    root.mkdir()
    staging.mkdir()
    outside.mkdir()

    # Create sources
    src1 = staging / "file1.txt"
    src2 = staging / "file2.txt"
    src1.write_text("content1")
    src2.write_text("content2")

    dest_dir = root / "sub" / "dir"
    dest1 = dest_dir / "file1.txt"
    dest2 = dest_dir / "file2.txt"

    verified_dirs: set[Path] = set()
    strat = SymlinkStrategy()

    # First deployment creates dest_dir and populates verified_dirs
    strat.deploy(src1, dest1, root, verified_dirs=verified_dirs)
    assert dest1.is_symlink()
    assert dest1.read_text() == "content1"
    assert dest_dir in verified_dirs

    # Second deployment hits verified_dirs fast path
    strat.deploy(src2, dest2, root, verified_dirs=verified_dirs)
    assert dest2.is_symlink()
    assert dest2.read_text() == "content2"

    # Outside root destination must still be blocked by resolve check
    outside_dest = outside / "bad.txt"
    with pytest.raises(ValueError, match="outside root"):
        strat.deploy(src1, outside_dest, root, verified_dirs=verified_dirs)


def test_copy_and_hardlink_verified_dirs(tmp_path: Path) -> None:
    root = tmp_path / "game_root"
    staging = tmp_path / "staging_root"
    root.mkdir()
    staging.mkdir()

    src = staging / "file.txt"
    src.write_text("hello world")

    # Copy strategy with verified_dirs
    dest_copy = root / "copy_sub" / "file.txt"
    v_dirs_copy: set[Path] = set()
    copy_strat = CopyStrategy()
    copy_strat.deploy(src, dest_copy, root, verified_dirs=v_dirs_copy)
    assert dest_copy.is_file()
    assert not dest_copy.is_symlink()
    assert (root / "copy_sub") in v_dirs_copy

    # Hardlink strategy with verified_dirs
    dest_hlink = root / "hlink_sub" / "file.txt"
    v_dirs_hlink: set[Path] = set()
    hlink_strat = HardlinkStrategy()
    hlink_strat.deploy(src, dest_hlink, root, verified_dirs=v_dirs_hlink)
    assert dest_hlink.is_file()
    assert (root / "hlink_sub") in v_dirs_hlink
