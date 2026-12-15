"""Filesystem rollback behavior for unlink-only and content-changing operations."""

import errno
import os
from pathlib import Path
from unittest.mock import patch

import pytest

from dunamodmanager.core.staging import deployment_transaction


@pytest.mark.parametrize("change", ["pruned", "replaced", "denied"])
def test_commit_cleanup_handles_ancestor_changes_during_verification(tmp_path, monkeypatch, change):
    game = tmp_path / "game"
    shared = game / "shared"
    leaf = shared / "leaf"
    leaf.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside_leaf = outside / "leaf"
    outside_leaf.mkdir(parents=True)
    sentinel = outside_leaf / "keep.bin"
    sentinel.write_bytes(b"unrelated data")
    original_lstat = os.lstat
    inspections = 0

    def change_after_presence_check(path, *args, **kwargs):
        nonlocal inspections
        if os.fspath(path) == str(shared):
            inspections += 1
            if inspections == 2:
                if change == "pruned":
                    leaf.rmdir()
                    shared.rmdir()
                elif change == "replaced":
                    shared.rename(game / "moved")
                    shared.symlink_to(outside, target_is_directory=True)
                else:
                    raise PermissionError(errno.EACCES, "ancestor inaccessible", str(shared))
        return original_lstat(path, *args, **kwargs)

    def commit_cleanup():
        with deployment_transaction() as journal:
            journal.record_cleanup_parents({(leaf, game)})
            monkeypatch.setattr(os, "lstat", change_after_presence_check)

    if change == "pruned":
        commit_cleanup()
        assert not shared.exists()
    else:
        with pytest.raises(RuntimeError, match="commit cleanup failed"):
            commit_cleanup()
        preserved = game / "moved" if change == "replaced" else shared
        assert (preserved / "leaf").is_dir()
    assert inspections >= 2
    assert game.is_dir()
    assert sentinel.read_bytes() == b"unrelated data"


def test_unlink_rollback_restores_hardlink_without_copying_payload(tmp_path: Path) -> None:
    source = tmp_path / "source.bin"
    destination = tmp_path / "deployed.bin"
    source.write_bytes(b"original")
    os.link(source, destination)
    with patch(
        "dunamodmanager.core.staging.shutil.copy2", side_effect=OSError(errno.ENOSPC, "full")
    ):
        with pytest.raises(ValueError, match="interrupted"):
            with deployment_transaction() as journal:
                journal.preserve(destination, tmp_path, unlink_only=True)
                destination.unlink()
                raise ValueError("interrupted")
    assert destination.read_bytes() == b"original"
    assert destination.samefile(source)
    assert not list(tmp_path.glob(".dmm_rollback_*"))


def test_content_snapshot_upgrades_unlink_snapshot_before_inplace_mutation(tmp_path: Path) -> None:
    source = tmp_path / "source.bin"
    destination = tmp_path / "deployed.bin"
    source.write_bytes(b"original")
    os.link(source, destination)
    with pytest.raises(ValueError):
        with deployment_transaction() as journal:
            journal.preserve(destination, tmp_path, unlink_only=True)
            journal.preserve(destination, tmp_path)
            destination.write_bytes(b"changed")
            raise ValueError("interrupted")
    assert source.read_bytes() == destination.read_bytes() == b"original"
    assert destination.samefile(source)


def test_containment_rechecked_when_parent_is_replaced_by_symlink(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    parent = root / "data"
    parent.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    with deployment_transaction() as journal:
        journal.preserve(parent / "first.bin", root)
        parent.rmdir()
        parent.symlink_to(outside, target_is_directory=True)
        with pytest.raises(ValueError, match="outside root"):
            journal.preserve(parent / "second.bin", root)
    assert list(outside.iterdir()) == []


@pytest.mark.parametrize("link_error", [errno.EXDEV, errno.EPERM, None])
def test_transform_clone_preserves_original_on_copy_or_link_failure(tmp_path, link_error):
    from dunamodmanager.core.utils.fs import contained_file_cloner

    source_root = tmp_path / "input"
    destination_root = tmp_path / "candidate"
    source_root.mkdir()
    destination_root.mkdir()
    source = source_root / "payload"
    destination = destination_root / "payload"
    source.write_bytes(b"source")
    destination.write_bytes(b"old destination")
    clone = contained_file_cloner(source_root, destination_root)
    if link_error is None:
        clone(source, destination)
        assert destination.samefile(source)
    else:

        def fail_copy(src, dst):
            Path(dst).write_bytes(b"partial")
            raise OSError(errno.ENOSPC, "full")

        with (
            patch(
                "dunamodmanager.core.utils.fs.os.link", side_effect=OSError(link_error, "no link")
            ),
            patch("dunamodmanager.core.utils.fs.shutil.copy2", side_effect=fail_copy),
            pytest.raises(OSError),
        ):
            clone(source, destination)
        assert destination.read_bytes() == b"old destination"
    assert source.read_bytes() == b"source"
    assert not list(destination_root.glob(".dmm_clone_*"))


def test_transform_clone_rechecks_changed_parent_after_first_file(tmp_path):
    from dunamodmanager.core.utils.fs import contained_file_cloner

    source_root = tmp_path / "input"
    destination_root = tmp_path / "candidate"
    outside = tmp_path / "outside"
    for directory in (source_root, destination_root, outside):
        directory.mkdir()
    source = source_root / "payload"
    source.write_bytes(b"source")
    parent = destination_root / "nested"
    parent.mkdir()
    clone = contained_file_cloner(source_root, destination_root)
    clone(source, parent / "one")
    (parent / "one").unlink()
    parent.rmdir()
    parent.symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError, match="outside root"):
        clone(source, parent / "two")
    assert list(outside.iterdir()) == []


@pytest.mark.parametrize("failure", [errno.ENOSPC, errno.EACCES, "interrupt"])
def test_unstage_rename_snapshot_rolls_back_and_commits_without_copying(
    tmp_path: Path, failure: int | str
) -> None:
    from dunamodmanager.core.staging import unstage_mod

    staging_root = tmp_path / "staging"
    staged = staging_root / "Package_00000000-0000-4000-8000-000000000001"
    staged.mkdir(parents=True)
    payload = staged / "asset.bin"
    payload.write_bytes(b"original staged payload")
    (staged / ".dmm_staged").write_text("pkg.zip", encoding="utf-8")
    original_ino = payload.stat().st_ino

    with (
        patch("dunamodmanager.core.staging.shutil.copytree", side_effect=AssertionError("no copy")),
        patch("dunamodmanager.core.staging.shutil.copy2", side_effect=AssertionError("no copy")),
    ):
        expected = KeyboardInterrupt if failure == "interrupt" else OSError
        with pytest.raises(expected):
            with deployment_transaction():
                unstage_mod(
                    "test_game",
                    "00000000-0000-4000-8000-000000000001",
                    "Package",
                    staging_dir=staged,
                )
                assert not staged.exists()
                if failure == "interrupt":
                    raise KeyboardInterrupt()
                raise OSError(failure, "injected failure")

        assert payload.read_bytes() == b"original staged payload"
        assert payload.stat().st_ino == original_ino
        assert not list(staging_root.glob(".dmm_rollback_*"))

        # Successful commit removes the deferred backup without copying bytes.
        with deployment_transaction():
            unstage_mod(
                "test_game", "00000000-0000-4000-8000-000000000001", "Package", staging_dir=staged
            )
        assert not staged.exists()
        assert not list(staging_root.glob(".dmm_rollback_*"))


def test_restage_rename_snapshot_rolls_back_and_commits_without_copytree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from zipfile import ZipFile

    from dunamodmanager.core.config import config
    from dunamodmanager.core.staging import extract_mod_to_staging

    staging_root = tmp_path / "staging"
    uid = "00000000-0000-4000-8000-000000000002"
    staged = staging_root / f"Package_{uid}"
    staged.mkdir(parents=True)
    old_file = staged / "asset.bin"
    old_file.write_bytes(b"old payload")
    (staged / "custom.ini").write_text("user=1", encoding="utf-8")
    (staged / ".dmm_staged").write_text("v1.zip", encoding="utf-8")
    old_ino = old_file.stat().st_ino

    archive = tmp_path / "v2.zip"
    with ZipFile(archive, "w") as zf:
        zf.writestr("asset.bin", b"new payload")

    monkeypatch.setattr(config, "get_game_staging_dir", lambda _g: staging_root)

    with (
        patch("dunamodmanager.core.staging.shutil.copytree", side_effect=AssertionError("no copy")),
        patch("dunamodmanager.core.staging.shutil.copy2", side_effect=AssertionError("no copy")),
    ):
        with pytest.raises(OSError):
            with deployment_transaction():
                extract_mod_to_staging(archive, "test_game", uid, "Package")
                assert (staged / "asset.bin").read_bytes() == b"new payload"
                raise OSError(errno.ENOSPC, "late failure")

        assert old_file.read_bytes() == b"old payload"
        assert old_file.stat().st_ino == old_ino
        assert (staged / "custom.ini").read_text(encoding="utf-8") == "user=1"
        assert (staged / ".dmm_staged").read_text(encoding="utf-8") == "v1.zip"
        assert not list(staging_root.glob(".dmm_rollback_*"))

        with deployment_transaction():
            extract_mod_to_staging(archive, "test_game", uid, "Package")
        assert (staged / "asset.bin").read_bytes() == b"new payload"
        assert not (staged / "custom.ini").exists()
        assert not list(staging_root.glob(".dmm_rollback_*"))


def test_unlink_only_preserve_falls_back_to_copy_when_hardlinks_unsupported(tmp_path: Path) -> None:
    destination = tmp_path / "deployed.bin"
    destination.write_bytes(b"copy-fallback-bytes")

    with patch("dunamodmanager.core.staging.os.link", side_effect=OSError(errno.EPERM, "no link")):
        with pytest.raises(RuntimeError, match="abort"):
            with deployment_transaction() as journal:
                journal.preserve(destination, tmp_path, unlink_only=True)
                destination.unlink()
                raise RuntimeError("abort")

    assert destination.read_bytes() == b"copy-fallback-bytes"
    assert not list(tmp_path.glob(".dmm_rollback_*"))


def test_preserve_invalidates_verified_dirs_when_cached_parent_removed(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    parent = root / "nested"
    parent.mkdir()
    verified_dirs = {parent}
    parent.rmdir()

    with deployment_transaction() as journal:
        journal.preserve(parent / "file.bin", root, unlink_only=True, verified_dirs=verified_dirs)

    assert parent not in verified_dirs


def test_transaction_rollback_evicts_removed_new_parents_from_verified_dirs(
    tmp_path: Path,
) -> None:
    """Rolling back a transaction removes rmdir'd new parents from verified_dirs."""
    root = tmp_path / "game"
    root.mkdir()
    shared_dir = root / "sub"
    verified_dirs: set[Path] = set()

    with pytest.raises(RuntimeError, match="abort"):
        with deployment_transaction() as journal:
            journal.preserve(
                shared_dir / "a.bin", root, unlink_only=True, verified_dirs=verified_dirs
            )
            shared_dir.mkdir()
            verified_dirs.add(shared_dir)
            (shared_dir / "a.bin").write_bytes(b"a")
            raise RuntimeError("abort")

    assert not shared_dir.exists()
    assert shared_dir not in verified_dirs


def test_transaction_rollback_reconciles_staging_index_for_extract_and_unstage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Rolling back extract_mod_to_staging or unstage_mod restores StagingIndex to disk state."""
    import zipfile

    from dunamodmanager.core.config import config
    from dunamodmanager.core.staging import (
        build_staging_index,
        extract_mod_to_staging,
        get_mod_staging_dir,
        get_staged_file_name,
        unstage_mod,
    )

    staging_root = tmp_path / "staging"
    staging_root.mkdir()
    monkeypatch.setattr(config, "staging_root", staging_root)

    game = "test_game"
    mod_uid = "3f2504e0-4f89-41d3-9a0c-0305e82c3301"
    mod_name = "RollbackIndexMod"

    archive_v1 = tmp_path / "mod_v1.zip"
    with zipfile.ZipFile(archive_v1, "w") as zf:
        zf.writestr("data/file.bin", b"v1")

    archive_v2 = tmp_path / "mod_v2.zip"
    with zipfile.ZipFile(archive_v2, "w") as zf:
        zf.writestr("data/file.bin", b"v2")

    sdir = extract_mod_to_staging(archive_v1, game, mod_uid, mod_name)
    idx = build_staging_index(game)
    assert get_staged_file_name(game, mod_uid, mod_name, staging_index=idx) == "mod_v1.zip"

    # 1. Rolled-back restage restores v1 on disk AND in StagingIndex
    with pytest.raises(RuntimeError, match="fail restage"):
        with deployment_transaction():
            extract_mod_to_staging(archive_v2, game, mod_uid, mod_name, staging_index=idx)
            assert get_staged_file_name(game, mod_uid, mod_name, staging_index=idx) == "mod_v2.zip"
            raise RuntimeError("fail restage")

    assert (sdir / "data" / "file.bin").read_bytes() == b"v1"
    assert get_staged_file_name(game, mod_uid, mod_name, staging_index=idx) == "mod_v1.zip"

    # 2. Rolled-back unstage restores v1 on disk AND in StagingIndex
    with pytest.raises(RuntimeError, match="fail unstage"):
        with deployment_transaction():
            unstage_mod(game, mod_uid, mod_name, staging_dir=sdir, staging_index=idx)
            assert get_staged_file_name(game, mod_uid, mod_name, staging_index=idx) is None
            raise RuntimeError("fail unstage")

    assert (sdir / "data" / "file.bin").read_bytes() == b"v1"
    assert get_mod_staging_dir(game, mod_uid, mod_name, staging_index=idx) == sdir
    assert get_staged_file_name(game, mod_uid, mod_name, staging_index=idx) == "mod_v1.zip"


@pytest.mark.parametrize("failure", [errno.ENOSPC, errno.EACCES, "interrupt"])
@pytest.mark.parametrize(
    "snapshot_mode",
    [
        "hardlink",
        "copy_fallback_exdev",
        "copy_fallback_eperm",
        "copy_single_link",
        "upgraded_content_backup",
    ],
)
def test_rollback_parent_symlink_swap_preserves_outside_sentinel_and_reports_relocated_backup(
    tmp_path: Path, failure: int | str, snapshot_mode: str
) -> None:
    game = tmp_path / "game"
    parent = game / "sub"
    outside = tmp_path / "outside"
    parent.mkdir(parents=True)
    outside.mkdir()

    sentinel = outside / "payload.bin"
    sentinel.write_bytes(b"outside user bytes")

    original = parent / "payload.bin"
    original.write_bytes(b"managed bytes")
    peer_link = tmp_path / "peer_source.bin"
    if snapshot_mode == "upgraded_content_backup":
        os.link(original, peer_link)

    link_ctx = (
        patch("dunamodmanager.core.staging.os.link", side_effect=OSError(errno.EXDEV, "xdev"))
        if snapshot_mode == "copy_fallback_exdev"
        else patch("dunamodmanager.core.staging.os.link", side_effect=OSError(errno.EPERM, "eperm"))
        if snapshot_mode == "copy_fallback_eperm"
        else None
    )

    with pytest.raises(RuntimeError, match="restoration failed") as exc_info:
        if link_ctx is not None:
            link_ctx.start()
        try:
            with deployment_transaction() as tx:
                if snapshot_mode == "copy_single_link":
                    tx.preserve(original, game, unlink_only=False)
                elif snapshot_mode == "upgraded_content_backup":
                    tx.preserve(original, game, unlink_only=True)
                    tx.preserve(original, game, unlink_only=False)
                else:
                    tx.preserve(original, game, unlink_only=True)
                original.unlink()
                parent.rename(game / "moved")
                parent.symlink_to(outside, target_is_directory=True)
                if failure == "interrupt":
                    raise KeyboardInterrupt()
                raise OSError(failure, "synthetic failure")
        finally:
            if link_ctx is not None:
                link_ctx.stop()

    assert sentinel.exists()
    assert sentinel.read_bytes() == b"outside user bytes"
    assert not list(outside.glob(".dmm_rollback_*"))

    moved_backups = sorted((game / "moved").glob(".dmm_rollback_*"))
    expected_count = 2 if snapshot_mode == "upgraded_content_backup" else 1
    assert len(moved_backups) == expected_count
    assert all(backup.read_bytes() == b"managed bytes" for backup in moved_backups)
    error_message = str(exc_info.value)
    for backup in moved_backups:
        assert str(backup) in error_message


def test_rollback_replaced_parent_directory_preserves_unmanaged_file_and_retains_backup(
    tmp_path: Path,
) -> None:
    game = tmp_path / "game"
    parent = game / "sub"
    parent.mkdir(parents=True)
    original = parent / "payload.bin"
    original.write_bytes(b"managed bytes")

    with pytest.raises(RuntimeError, match="restoration failed") as exc_info:
        with deployment_transaction() as tx:
            tx.preserve(original, game, unlink_only=True)
            original.unlink()
            parent.rename(game / "moved")
            parent.mkdir()
            (parent / "payload.bin").write_bytes(b"unmanaged replacement bytes")
            raise OSError(errno.ENOSPC, "synthetic ENOSPC")

    assert (parent / "payload.bin").read_bytes() == b"unmanaged replacement bytes"
    moved_backups = list((game / "moved").glob(".dmm_rollback_*"))
    assert len(moved_backups) == 1
    assert moved_backups[0].read_bytes() == b"managed bytes"
    assert str(moved_backups[0]) in str(exc_info.value)


@pytest.mark.parametrize("swap_level", ["root", "ancestor", "created_parent"])
def test_rollback_root_or_ancestor_replacement_fails_closed_for_file_and_created_parents(
    tmp_path: Path, swap_level: str
) -> None:
    game = tmp_path / "game"
    outside = tmp_path / "outside"
    outside.mkdir()

    if swap_level == "root":
        target_dir = game / "a" / "b"
        target_dir.mkdir(parents=True)
        original = target_dir / "payload.bin"
        original.write_bytes(b"managed root bytes")
        sentinel = outside / "a" / "b" / "payload.bin"
        sentinel.parent.mkdir(parents=True)
        sentinel.write_bytes(b"outside root sentinel")
        outside_empty = outside / "new_dir"
        outside_empty.mkdir()

        with pytest.raises(RuntimeError, match="restoration failed") as exc_info:
            with deployment_transaction() as tx:
                tx.preserve(original, game, unlink_only=True)
                tx.preserve(game / "new_dir" / "added.bin", game, unlink_only=True)
                original.unlink()
                game.rename(tmp_path / "game_moved")
                game.symlink_to(outside, target_is_directory=True)
                raise OSError(errno.ENOSPC, "root swapped")

        assert sentinel.read_bytes() == b"outside root sentinel"
        assert outside_empty.is_dir()
        moved_backups = list((tmp_path / "game_moved" / "a" / "b").glob(".dmm_rollback_*"))
        assert len(moved_backups) == 1
        assert moved_backups[0].read_bytes() == b"managed root bytes"
        assert str(moved_backups[0]) in str(exc_info.value)
    elif swap_level == "ancestor":
        target_dir = game / "a" / "b"
        target_dir.mkdir(parents=True)
        original = target_dir / "payload.bin"
        original.write_bytes(b"managed ancestor bytes")
        sentinel = outside / "b" / "payload.bin"
        sentinel.parent.mkdir(parents=True)
        sentinel.write_bytes(b"outside ancestor sentinel")

        with pytest.raises(RuntimeError, match="restoration failed") as exc_info:
            with deployment_transaction() as tx:
                tx.preserve(original, game, unlink_only=True)
                original.unlink()
                (game / "a").rename(game / "a_moved")
                (game / "a").symlink_to(outside, target_is_directory=True)
                raise OSError(errno.EACCES, "ancestor swapped")

        assert sentinel.read_bytes() == b"outside ancestor sentinel"
        moved_backups = list((game / "a_moved" / "b").glob(".dmm_rollback_*"))
        assert len(moved_backups) == 1
        assert moved_backups[0].read_bytes() == b"managed ancestor bytes"
        assert str(moved_backups[0]) in str(exc_info.value)
    else:
        game.mkdir(parents=True)
        sentinel = outside / "created.bin"
        sentinel.write_bytes(b"outside created sentinel")
        outside_empty = outside / "empty_sub"
        outside_empty.mkdir()

        with pytest.raises(RuntimeError, match="restoration failed"):
            with deployment_transaction() as tx:
                tx.preserve(game / "new_sub" / "created.bin", game, unlink_only=True)
                tx.preserve(game / "new_sub" / "empty_sub" / "nested.bin", game, unlink_only=True)
                (game / "new_sub").symlink_to(outside, target_is_directory=True)
                raise OSError(errno.ENOSPC, "created parent swapped")

        assert sentinel.read_bytes() == b"outside created sentinel"
        assert outside_empty.is_dir()
        assert (game / "new_sub").is_symlink()


@pytest.mark.parametrize("dir_mode", ["rename_snapshot", "copytree_snapshot"])
@pytest.mark.parametrize("failure", [errno.ENOSPC, errno.EACCES, "interrupt"])
def test_rollback_directory_snapshot_parent_swap_preserves_outside_directory(
    tmp_path: Path, dir_mode: str, failure: int | str
) -> None:
    staging_root = tmp_path / "staging"
    staged = staging_root / "Package_dir"
    staged.mkdir(parents=True)
    (staged / "asset.bin").write_bytes(b"original staged dir bytes")

    outside = tmp_path / "outside"
    outside_pkg = outside / "Package_dir"
    outside_pkg.mkdir(parents=True)
    outside_sentinel = outside_pkg / "sentinel.bin"
    outside_sentinel.write_bytes(b"outside dir sentinel")

    with pytest.raises(RuntimeError, match="restoration failed") as exc_info:
        with deployment_transaction() as tx:
            if dir_mode == "rename_snapshot":
                assert tx.preserve_replace_dir(staged, root=staging_root)
            else:
                tx.preserve(staged, root=staging_root)
                (staged / "asset.bin").write_bytes(b"mutated")
            staging_root.rename(tmp_path / "staging_moved")
            staging_root.symlink_to(outside, target_is_directory=True)
            if failure == "interrupt":
                raise KeyboardInterrupt()
            raise OSError(failure, "dir parent swapped")

    assert outside_sentinel.read_bytes() == b"outside dir sentinel"
    moved_backups = list((tmp_path / "staging_moved").glob(".dmm_rollback_*"))
    assert len(moved_backups) == 1
    assert (moved_backups[0] / "asset.bin").read_bytes() == b"original staged dir bytes"
    assert str(moved_backups[0]) in str(exc_info.value)


def test_rollback_relocated_backup_parent_and_swapped_backup_entry_fail_closed(
    tmp_path: Path,
) -> None:
    # 1. Descendant backup relocated to outer parent, then outer parent swapped.
    game = tmp_path / "game"
    inner = game / "outer" / "inner"
    inner.mkdir(parents=True)
    child = inner / "item.bin"
    child.write_bytes(b"child original")

    outside = tmp_path / "outside"
    (outside / "inner").mkdir(parents=True)
    outside_sentinel = outside / "inner" / "item.bin"
    outside_sentinel.write_bytes(b"outside nested sentinel")

    with pytest.raises(RuntimeError, match="restoration failed") as exc_info:
        with deployment_transaction() as tx:
            tx.preserve(child, game, unlink_only=True)
            assert tx.preserve_replace_dir(inner, root=game)
            (game / "outer").rename(game / "outer_moved")
            (game / "outer").symlink_to(outside, target_is_directory=True)
            raise OSError(errno.ENOSPC, "outer backup parent swapped")

    assert outside_sentinel.read_bytes() == b"outside nested sentinel"
    moved_backups = sorted((game / "outer_moved").glob(".dmm_rollback_*"))
    assert len(moved_backups) == 2
    error_message = str(exc_info.value)
    for backup in moved_backups:
        assert str(backup) in error_message

    # 2. Backup path itself swapped with an unmanaged file while destination parent is intact.
    clean_root = tmp_path / "clean_root"
    clean_root.mkdir()
    target = clean_root / "target.bin"
    target.write_bytes(b"original target")

    with pytest.raises(RuntimeError, match="restoration failed") as exc_info_2:
        with deployment_transaction() as tx:
            tx.preserve(target, clean_root, unlink_only=False)
            backups = list(clean_root.glob(".dmm_rollback_*"))
            assert len(backups) == 1
            backup_path = backups[0]
            relocated_backup = clean_root / "kept_elsewhere.bin"
            backup_path.rename(relocated_backup)
            backup_path.write_bytes(b"unmanaged decoy")
            target.write_bytes(b"current target")
            raise OSError(errno.ENOSPC, "backup entry swapped")

    # Destination is not wiped when its backup cannot be verified, and decoy is preserved.
    assert target.read_bytes() == b"current target"
    assert backup_path.read_bytes() == b"unmanaged decoy"
    assert relocated_backup.read_bytes() == b"original target"
    assert "was replaced" in str(exc_info_2.value)


@pytest.mark.parametrize(
    "scenario",
    [
        "file_backup_parent_swap",
        "dir_backup_root_swap",
        "cleanup_parent_swap",
        "cleanup_root_swap",
    ],
)
def test_commit_cleanup_fails_closed_on_backup_parent_or_root_replacement(
    tmp_path: Path, scenario: str
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()

    if scenario == "file_backup_parent_swap":
        game = tmp_path / "game"
        parent = game / "sub"
        parent.mkdir(parents=True)
        original = parent / "payload.bin"
        original.write_bytes(b"managed bytes")
        outside_sentinel: Path | None = None

        with pytest.raises(RuntimeError, match="commit cleanup failed") as exc_info:
            with deployment_transaction() as tx:
                tx.preserve(original, game, unlink_only=True)
                backups = list(parent.glob(".dmm_rollback_*"))
                assert len(backups) == 1
                outside_sentinel = outside / backups[0].name
                outside_sentinel.write_bytes(b"outside backup sentinel")
                parent.rename(game / "moved")
                parent.symlink_to(outside, target_is_directory=True)

        assert outside_sentinel is not None
        assert outside_sentinel.read_bytes() == b"outside backup sentinel"
        moved_backups = list((game / "moved").glob(".dmm_rollback_*"))
        assert len(moved_backups) == 1
        assert moved_backups[0].read_bytes() == b"managed bytes"
        assert str(moved_backups[0]) in str(exc_info.value)
    elif scenario == "dir_backup_root_swap":
        staging_root = tmp_path / "staging"
        pkg = staging_root / "Package_dir"
        pkg.mkdir(parents=True)
        (pkg / "asset.bin").write_bytes(b"staged bytes")
        outside_sentinel_dir: Path | None = None

        with pytest.raises(RuntimeError, match="commit cleanup failed") as exc_info:
            with deployment_transaction() as tx:
                assert tx.preserve_replace_dir(pkg, root=staging_root)
                backups = list(staging_root.glob(".dmm_rollback_*"))
                assert len(backups) == 1
                outside_sentinel_dir = outside / backups[0].name
                outside_sentinel_dir.mkdir()
                (outside_sentinel_dir / "keep.bin").write_bytes(b"outside dir sentinel")
                staging_root.rename(tmp_path / "staging_moved")
                staging_root.symlink_to(outside, target_is_directory=True)

        assert outside_sentinel_dir is not None
        assert (outside_sentinel_dir / "keep.bin").read_bytes() == b"outside dir sentinel"
        moved_backups = list((tmp_path / "staging_moved").glob(".dmm_rollback_*"))
        assert len(moved_backups) == 1
        assert (moved_backups[0] / "asset.bin").read_bytes() == b"staged bytes"
        assert str(moved_backups[0]) in str(exc_info.value)
    elif scenario == "cleanup_parent_swap":
        game = tmp_path / "game"
        deep = game / "a" / "b"
        deep.mkdir(parents=True)
        outside_b = outside / "b"
        outside_b.mkdir()

        with pytest.raises(RuntimeError, match="commit cleanup failed"):
            with deployment_transaction() as tx:
                tx.record_cleanup_parents({(deep, game)})
                (game / "a").rename(game / "a_moved")
                (game / "a").symlink_to(outside, target_is_directory=True)

        assert outside_b.is_dir()
        assert (game / "a_moved" / "b").is_dir()
    else:
        game = tmp_path / "game"
        deep = game / "a" / "b"
        deep.mkdir(parents=True)
        outside_deep = outside / "a" / "b"
        outside_deep.mkdir(parents=True)

        with pytest.raises(RuntimeError, match="commit cleanup failed"):
            with deployment_transaction() as tx:
                tx.record_cleanup_parents({(deep, game)})
                game.rename(tmp_path / "game_moved")
                game.symlink_to(outside, target_is_directory=True)

        assert outside_deep.is_dir()
        assert (tmp_path / "game_moved" / "a" / "b").is_dir()


def test_tree_source_hardlink_restoration_fails_closed_when_tree_root_swapped(
    tmp_path: Path,
) -> None:
    staging_root = tmp_path / "staging"
    staged = staging_root / "Package_dir"
    staged.mkdir(parents=True)
    staged_file = staged / "payload.bin"
    staged_file.write_bytes(b"original hardlinked")

    game = tmp_path / "game"
    game.mkdir()
    deployed = game / "payload.bin"
    os.link(staged_file, deployed)

    outside = tmp_path / "outside"
    outside.mkdir()
    outside_sentinel = outside / "payload.bin"
    outside_sentinel.write_bytes(b"outside tree sentinel")

    orig_rename = Path.rename
    swapped = False

    def swap_tree_after_restore(self_p: Path, target: Path) -> Path:
        nonlocal swapped
        res = orig_rename(self_p, target)
        if Path(target) == staged and not swapped:
            swapped = True
            orig_rename(staged, staging_root / "Package_dir_moved")
            staged.symlink_to(outside, target_is_directory=True)
        return res

    with patch.object(Path, "rename", swap_tree_after_restore):
        with pytest.raises(RuntimeError, match="restoration failed"):
            with deployment_transaction() as tx:
                tx.preserve(deployed, game, unlink_only=False)
                tx.preserve(staged, staging_root)
                staged_file.write_bytes(b"mutated bytes")
                raise OSError(errno.ENOSPC, "trigger rollback")

    assert swapped
    assert outside_sentinel.read_bytes() == b"outside tree sentinel"
    assert not deployed.samefile(outside_sentinel)


def test_real_directory_replacement_fails_closed_for_new_parents_descendants_and_cleanup(
    tmp_path: Path,
) -> None:
    # 1. Newly created parent observed during a second preserve, then replaced by a new real dir.
    game = tmp_path / "game_new"
    game.mkdir()
    new_sub = game / "new_sub"
    with pytest.raises(RuntimeError, match="restoration failed"):
        with deployment_transaction() as tx:
            tx.preserve(new_sub / "a.bin", game, unlink_only=True)
            new_sub.mkdir()
            (new_sub / "a.bin").write_bytes(b"managed a")
            tx.preserve(new_sub / "b.bin", game, unlink_only=True)
            (new_sub / "b.bin").write_bytes(b"managed b")
            new_sub.rename(game / "new_sub_moved")
            new_sub.mkdir()
            (new_sub / "a.bin").write_bytes(b"unmanaged a")
            raise OSError(errno.ENOSPC, "replaced created dir")

    assert (new_sub / "a.bin").read_bytes() == b"unmanaged a"

    # 2. Absent descendant preserved before parent replaced in place, then copytree preserve(dir).
    game_copy = tmp_path / "game_copy"
    sub = game_copy / "pkg" / "sub"
    sub.mkdir(parents=True)
    with pytest.raises(RuntimeError, match="restoration failed") as desc_exc:
        with deployment_transaction() as tx:
            tx.preserve(sub / "new.bin", game_copy, unlink_only=True)
            sub.rename(game_copy / "pkg" / "sub_moved")
            sub.mkdir()
            (sub / "new.bin").write_bytes(b"unmanaged new")
            tx.preserve(game_copy / "pkg", game_copy)

    assert "Cannot snapshot directory" in str(desc_exc.value.__context__)
    assert (sub / "new.bin").read_bytes() == b"unmanaged new"

    # 3. Cleanup parent replaced in place with a new real directory before commit.
    game_clean = tmp_path / "game_clean"
    deep = game_clean / "a" / "b"
    deep.mkdir(parents=True)
    with pytest.raises(RuntimeError, match="commit cleanup failed"):
        with deployment_transaction() as tx:
            tx.record_cleanup_parents({(deep, game_clean)})
            (game_clean / "a").rename(game_clean / "a_moved")
            (game_clean / "a" / "b").mkdir(parents=True)

    assert (game_clean / "a" / "b").is_dir()
    assert (game_clean / "a_moved" / "b").is_dir()


@pytest.mark.parametrize("target_kind", ["outside", "relocated_self"])
def test_ancestor_above_root_swap_fails_closed(tmp_path: Path, target_kind: str) -> None:
    container = tmp_path / "container"
    game = container / "game"
    sub = game / "sub"
    sub.mkdir(parents=True)
    original = sub / "payload.bin"
    original.write_bytes(b"managed bytes")

    outside_container = tmp_path / "outside_container"
    outside_sentinel = outside_container / "game" / "sub" / "payload.bin"
    outside_sentinel.parent.mkdir(parents=True)
    outside_sentinel.write_bytes(b"outside ancestor sentinel")

    with pytest.raises(RuntimeError, match="restoration failed") as exc_info:
        with deployment_transaction() as tx:
            tx.preserve(original, game, unlink_only=True)
            original.unlink()
            moved_container = tmp_path / "container_moved"
            container.rename(moved_container)
            if target_kind == "outside":
                container.symlink_to(outside_container, target_is_directory=True)
            else:
                container.symlink_to(moved_container, target_is_directory=True)
            raise OSError(errno.ENOSPC, "ancestor above root swapped")

    assert outside_sentinel.read_bytes() == b"outside ancestor sentinel"
    moved_backups = list((tmp_path / "container_moved" / "game" / "sub").glob(".dmm_rollback_*"))
    assert len(moved_backups) == 1
    assert moved_backups[0].read_bytes() == b"managed bytes"
    assert str(moved_backups[0]) in str(exc_info.value)


def test_backup_discovery_falls_back_to_bounded_walk_when_fd_pinning_unavailable(
    tmp_path: Path,
) -> None:
    game = tmp_path / "game"
    parent = game / "sub"
    outside = tmp_path / "outside"
    parent.mkdir(parents=True)
    outside.mkdir()
    sentinel = outside / "payload.bin"
    sentinel.write_bytes(b"outside fallback sentinel")
    original = parent / "payload.bin"
    original.write_bytes(b"managed fallback bytes")

    with patch("dunamodmanager.core.staging.os.open", side_effect=OSError(errno.EMFILE, "emfile")):
        with pytest.raises(RuntimeError, match="restoration failed") as exc_info:
            with deployment_transaction() as tx:
                tx.preserve(original, game, unlink_only=True)
                original.unlink()
                parent.rename(game / "moved")
                parent.symlink_to(outside, target_is_directory=True)
                raise OSError(errno.ENOSPC, "fallback discovery")

    assert sentinel.read_bytes() == b"outside fallback sentinel"
    moved_backups = list((game / "moved").glob(".dmm_rollback_*"))
    assert len(moved_backups) == 1
    assert moved_backups[0].read_bytes() == b"managed fallback bytes"
    assert str(moved_backups[0]) in str(exc_info.value)


def test_legitimate_in_root_symlink_cleanup_and_nested_new_parents_under_preserved_dir(
    tmp_path: Path,
) -> None:
    # 1. Legitimate in-root symlink parent stops commit cleanup cleanly without error.
    game = tmp_path / "game_sym"
    real_dir = game / "real"
    real_dir.mkdir(parents=True)
    link_dir = game / "link"
    link_dir.symlink_to(real_dir, target_is_directory=True)
    nested = link_dir / "nested"
    nested.mkdir()
    target = nested / "file.bin"
    target.write_bytes(b"payload")

    with deployment_transaction() as tx:
        tx.preserve(target, game, unlink_only=True)
        target.unlink()
        tx.record_cleanup_parents({(nested, game)})

    assert not nested.exists()
    assert link_dir.is_symlink()
    assert real_dir.is_dir()

    # 2. Absent directory preserved via preserve_replace_dir, then nested child preserved,
    #    rolls back cleanly.
    staging_root = tmp_path / "staging_absent"
    staging_root.mkdir()
    pkg = staging_root / "Package_new"
    with pytest.raises(OSError, match="clean rollback"):
        with deployment_transaction() as tx:
            assert not tx.preserve_replace_dir(pkg, root=staging_root)
            pkg.mkdir()
            tx.preserve(pkg / "nested" / "file.bin", staging_root, unlink_only=True)
            (pkg / "nested").mkdir()
            (pkg / "nested" / "file.bin").write_bytes(b"created")
            raise OSError(errno.ENOSPC, "clean rollback")

    assert not pkg.exists()

    # 3. Nested new parent preserved before copytree preserve(dir) rolls back cleanly.
    game_tree = tmp_path / "game_tree"
    tree_dir = game_tree / "pkg"
    tree_dir.mkdir(parents=True)
    (tree_dir / "keep.bin").write_bytes(b"keep")
    with pytest.raises(OSError, match="copytree rollback"):
        with deployment_transaction() as tx:
            tx.preserve(tree_dir / "new_sub" / "added.bin", game_tree, unlink_only=True)
            tx.preserve(tree_dir, game_tree)
            (tree_dir / "new_sub").mkdir()
            (tree_dir / "new_sub" / "added.bin").write_bytes(b"added")
            raise OSError(errno.ENOSPC, "copytree rollback")

    assert (tree_dir / "keep.bin").read_bytes() == b"keep"
    assert not (tree_dir / "new_sub").exists()
