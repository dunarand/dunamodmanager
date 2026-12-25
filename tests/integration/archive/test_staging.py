import errno
import zipfile
from pathlib import Path
from typing import Any, BinaryIO
from unittest.mock import patch

import pytest

from dunamodmanager.core.archive import InvalidArchiveError
from dunamodmanager.core.staging import extract_mod_to_staging

pytestmark = pytest.mark.usefixtures("test_plugin")


def test_extract_mod_to_staging_success(tmp_path: Path) -> None:
    archive_path = tmp_path / "mod_123.zip"
    with zipfile.ZipFile(archive_path, "w") as archive:
        archive.writestr("mod_file.bin", b"bin content")

    with patch("dunamodmanager.core.staging.config") as mock_config:
        # Mock config staging dir
        staging_root = tmp_path / "staging_root"
        staging_root.mkdir()
        mock_config.get_game_staging_dir.return_value = staging_root

        # Run extraction
        staged_dir = extract_mod_to_staging(
            archive_path, "test_game", "00000000-0000-4000-8000-000000000123", "Test Mod"
        )

        assert staged_dir == staging_root / "Test_Mod_00000000-0000-4000-8000-000000000123"
        assert (staged_dir / "mod_file.bin").read_bytes() == b"bin content"


def test_extract_mod_to_staging_clears_existing(tmp_path: Path) -> None:
    archive_path = tmp_path / "mod_123.zip"
    with zipfile.ZipFile(archive_path, "w") as archive:
        archive.writestr("mod_file.bin", b"bin content")

    with patch("dunamodmanager.core.staging.config") as mock_config:
        staging_root = tmp_path / "staging_root"
        staging_root.mkdir()
        mock_config.get_game_staging_dir.return_value = staging_root

        # Pre-create staging dir with a dummy file
        existing_dir = staging_root / "Test_Mod_00000000-0000-4000-8000-000000000123"
        existing_dir.mkdir()
        (existing_dir / "old_file.txt").touch()

        # Run extraction
        staged_dir = extract_mod_to_staging(
            archive_path, "test_game", "00000000-0000-4000-8000-000000000123", "Test Mod"
        )

        # Assert the directory was recreated and old_file.txt is gone
        assert (staged_dir / "mod_file.bin").read_bytes() == b"bin content"
        assert not (staged_dir / "old_file.txt").exists()


def test_extract_mod_to_staging_flaky_directory_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    Verify extract_mod_to_staging succeeds with rename-and-delete even if
    rmtree encounters transient ENOTEMPTY.
    """
    import errno
    import shutil

    archive_path = tmp_path / "mod_123.zip"
    with zipfile.ZipFile(archive_path, "w") as archive:
        archive.writestr("mod_file.bin", b"bin content")

    with patch("dunamodmanager.core.staging.config") as mock_config:
        staging_root = tmp_path / "staging_root"
        staging_root.mkdir()
        mock_config.get_game_staging_dir.return_value = staging_root

        existing_dir = staging_root / "Test_Mod_00000000-0000-4000-8000-000000000123"
        existing_dir.mkdir()
        (existing_dir / "old_file.txt").touch()

        real_rmtree = shutil.rmtree
        attempts = 0

        def flaky_rmtree(path: Any, *args: Any, **kwargs: Any) -> Any:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise OSError(errno.ENOTEMPTY, "Directory not empty")
            return real_rmtree(path, *args, **kwargs)

        monkeypatch.setattr("shutil.rmtree", flaky_rmtree)

        staged_dir = extract_mod_to_staging(
            archive_path, "test_game", "00000000-0000-4000-8000-000000000123", "Test Mod"
        )
        assert (staged_dir / "mod_file.bin").read_bytes() == b"bin content"
        assert not (staged_dir / "old_file.txt").exists()


def test_extract_mod_to_staging_cleanup_on_failure(tmp_path: Path) -> None:
    archive_path = tmp_path / "mod_123.zip"
    archive_path.write_bytes(b"PK\x03\x04truncated")

    with patch("dunamodmanager.core.staging.config") as mock_config:
        staging_root = tmp_path / "staging_root"
        staging_root.mkdir()
        mock_config.get_game_staging_dir.return_value = staging_root

        with pytest.raises(InvalidArchiveError):
            extract_mod_to_staging(
                archive_path, "test_game", "00000000-0000-4000-8000-000000000123", "Test Mod"
            )

        assert list(staging_root.iterdir()) == []


@pytest.mark.parametrize("failure", [None, errno.ENOSPC, errno.EACCES])
def test_stage_java_mod_keeps_package_and_rolls_back_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: int | None
) -> None:
    archive_path = tmp_path / "sample.JAR"
    staging_root = tmp_path / "staging"
    with zipfile.ZipFile(archive_path, "w") as archive:
        archive.writestr("META-INF/MANIFEST.MF", "Manifest-Version: 1.0\n")
        archive.writestr("example/Sample.class", b"class payload")
    package = archive_path.read_bytes()
    mod_uid = "00000000-0000-4000-8000-000000000123"

    with patch("dunamodmanager.core.staging.config") as mock_config:
        mock_config.get_game_staging_dir.return_value = staging_root
        staged_dir = extract_mod_to_staging(archive_path, "test_game", mod_uid, "Sample")

        assert sorted(path.name for path in staged_dir.iterdir()) == [
            ".dmm_staged",
            archive_path.name,
        ]
        assert (staged_dir / archive_path.name).read_bytes() == package

        if failure is None:
            archive_path.write_bytes(b"PK\x03\x04truncated")
            with pytest.raises(InvalidArchiveError):
                extract_mod_to_staging(archive_path, "test_game", mod_uid, "Sample")
        else:

            def fail_copy(source: BinaryIO, destination: BinaryIO) -> None:
                destination.write(source.read(8))
                raise OSError(failure, "Copy failed")

            monkeypatch.setattr("dunamodmanager.core.archive.shutil.copyfileobj", fail_copy)
            with pytest.raises(OSError) as exc:
                extract_mod_to_staging(archive_path, "test_game", mod_uid, "Sample")
            assert exc.value.errno == failure

        assert (staged_dir / archive_path.name).read_bytes() == package
        assert list(staging_root.iterdir()) == [staged_dir]


def test_symlink_strategy_success_and_overwrite(tmp_path: Path) -> None:
    from dunamodmanager.core.plugins.strategies import SymlinkStrategy

    root = tmp_path / "game_root"
    staging = tmp_path / "staging_root"
    root.mkdir()
    staging.mkdir()

    source1 = staging / "file1.txt"
    source1.write_text("hello 1")

    source2 = staging / "file2.txt"
    source2.write_text("hello 2")

    dest = root / "subdir" / "nested" / "target.txt"

    # Create initial symlink
    SymlinkStrategy().deploy(source1, dest, root)
    assert dest.is_symlink()
    assert dest.read_text() == "hello 1"

    # Overwrite existing symlink with new source
    SymlinkStrategy().deploy(source2, dest, root)
    assert dest.is_symlink()
    assert dest.read_text() == "hello 2"


def test_symlink_strategy_outside_root_raises(tmp_path: Path) -> None:
    from dunamodmanager.core.plugins.strategies import SymlinkStrategy

    root = tmp_path / "game_root"
    outside = tmp_path / "outside_dir"
    staging = tmp_path / "staging_root"
    root.mkdir()
    outside.mkdir()
    staging.mkdir()

    source = staging / "file.txt"
    source.write_text("hello")

    dest = outside / "target.txt"
    with pytest.raises(ValueError, match="outside root"):
        SymlinkStrategy().deploy(source, dest, root)

    assert list(outside.iterdir()) == []
    assert list(root.iterdir()) == []
    assert source.read_text() == "hello"


def test_get_staged_file_name_and_marker(tmp_path: Path) -> None:
    from dunamodmanager.core.staging import (
        get_staged_file_name,
        stage_mod,
    )

    archive_path = tmp_path / "mod_v1.zip"
    with zipfile.ZipFile(archive_path, "w") as archive:
        archive.writestr("mod_file.bin", b"bin content")

    with patch("dunamodmanager.core.staging.config") as mock_config:
        staging_root = tmp_path / "staging_root"
        staging_root.mkdir()
        mock_config.get_game_staging_dir.return_value = staging_root

        # Initially no staging dir
        assert (
            get_staged_file_name("test_game", "00000000-0000-4000-8000-000000000123", "Test Mod")
            is None
        )

        staged_dir = extract_mod_to_staging(
            archive_path, "test_game", "00000000-0000-4000-8000-000000000123", "Test Mod"
        )
        assert (staged_dir / "mod_file.bin").read_bytes() == b"bin content"
        assert (
            get_staged_file_name("test_game", "00000000-0000-4000-8000-000000000123", "Test Mod")
            == "mod_v1.zip"
        )

        # Stage mod into deployment root and ensure .dmm_staged is not linked
        deployment_root = tmp_path / "game_deployment"
        deployment_root.mkdir()

        created = stage_mod(staged_dir, deployment_root)
        assert len(created) == 1
        assert (deployment_root / "mod_file.bin").read_bytes() == b"bin content"
        assert not (deployment_root / ".dmm_staged").exists()


def test_stage_and_disable_mod_with_copy_and_symlink(
    tmp_path: Path,
) -> None:
    from dunamodmanager.core.staging import (
        disable_mod,
        stage_mod,
    )

    staging_root = tmp_path / "staging" / "test_game"
    staging_root.mkdir(parents=True)
    deployment_root = tmp_path / "deploy" / "test_game"
    deployment_root.mkdir(parents=True)

    mod_dir = staging_root / "Sample_Mod_00000000-0000-4000-8000-000000000999"
    mod_dir.mkdir()

    # 1. Lua script -> CopyStrategy
    lua_file = (
        mod_dir / "bin" / "x64" / "plugins" / "script_loader" / "mods" / "sample" / "init.lua"
    )
    lua_file.parent.mkdir(parents=True)
    lua_file.write_text("print('sample mod')")

    # 2. Archive file -> SymlinkStrategy
    archive_file = mod_dir / "archive" / "pc" / "mod" / "sample.archive"
    archive_file.parent.mkdir(parents=True)
    archive_file.write_text("archive data")

    # 3. Ignored files: codes.txt, preview.png, variant.zip
    codes_file = mod_dir / "codes.txt"
    codes_file.write_text("item code: 1234")
    preview_file = mod_dir / "preview.png"
    preview_file.write_bytes(b"dummy png bytes")
    variant_zip = mod_dir / "optional_variant.zip"
    variant_zip.write_bytes(b"PK\x05\x06" + b"\x00" * 18)

    from dunamodmanager.core.plugins.base import BaseGamePlugin
    from dunamodmanager.core.plugins.models import DeploymentRule

    plugin = BaseGamePlugin(
        "test_game",
        "test_game",
        "Test Game",
        deployment_root=deployment_root,
        deployment_rules=[
            DeploymentRule("**/*.lua", "copy"),
            DeploymentRule("**/*.archive", "symlink"),
            DeploymentRule("**", "ignore"),
        ],
    )

    # Stage mod
    deployed = stage_mod(mod_dir, deployment_root, plugin=plugin)
    assert len(deployed) == 2

    # Check deployed files
    deployed_lua = (
        deployment_root
        / "bin"
        / "x64"
        / "plugins"
        / "script_loader"
        / "mods"
        / "sample"
        / "init.lua"
    )
    deployed_arc = deployment_root / "archive" / "pc" / "mod" / "sample.archive"

    assert deployed_lua.exists()
    assert not deployed_lua.is_symlink()
    assert deployed_lua.read_text() == "print('sample mod')"
    assert not deployed_lua.samefile(lua_file)

    assert deployed_arc.exists()
    assert deployed_arc.is_symlink()
    assert deployed_arc.read_text() == "archive data"
    assert deployed_arc.resolve(strict=True) == archive_file

    # Verify ignored files were NOT deployed to game deployment root
    assert not (deployment_root / "codes.txt").exists()
    assert not (deployment_root / "preview.png").exists()
    assert not (deployment_root / "optional_variant.zip").exists()

    # Verify ignored files remain in mod staging directory
    assert codes_file.exists()
    assert preview_file.exists()
    assert variant_zip.exists()

    # Verify .dmm_manifest.json
    manifest_path = mod_dir / ".dmm_manifest.json"
    assert manifest_path.exists()

    # Disable mod
    disable_mod(mod_dir, deployment_root)

    # Verify both copied file and symlink are removed
    assert not deployed_lua.exists()
    assert not deployed_arc.is_symlink()
    assert not deployed_arc.exists()
    assert lua_file.read_text() == "print('sample mod')"
    assert archive_file.read_text() == "archive data"
    assert not manifest_path.exists()


def test_get_mod_staging_dir_matches_existing_folder_after_title_change(
    tmp_path: Path,
) -> None:
    """
    If a mod was staged under an older title format (e.g. Title · Variant),
    get_mod_staging_dir still locates the existing folder by mod_uid and
    affinity.
    """
    from dunamodmanager.core.staging import get_mod_staging_dir

    staging_root = tmp_path / "staging_root"
    staging_root.mkdir()

    # Create folder from older title format
    old_folder = staging_root / "Sample_Framework___Variant_00000000-0000-4000-8000-000000021422"
    old_folder.mkdir()
    (old_folder / ".dmm_manifest.json").write_text("{}")
    (old_folder / ".dmm_staged").write_text("mod_file.zip")

    with patch("dunamodmanager.core.staging.config") as mock_config:
        mock_config.get_game_staging_dir.return_value = staging_root
        mock_config.staging_root = staging_root

        # Query with newly unified title
        found = get_mod_staging_dir(
            "test_game",
            "00000000-0000-4000-8000-000000021422",
            "Sample Interactions Framework",
            file_name="mod_file.zip",
        )
        assert found == old_folder


def test_directory_watcher_staging_root_monitoring(tmp_path: Path) -> None:
    from unittest.mock import MagicMock

    import gi

    gi.require_version("Gio", "2.0")
    from gi.repository import Gio  # type: ignore[attr-defined]

    from dunamodmanager.core.watcher import DirectoryWatcher

    mock_db = MagicMock()
    callback_called = []

    watcher = DirectoryWatcher(mock_db, on_changed=lambda: callback_called.append(True))
    with patch("dunamodmanager.core.watcher.config") as mock_config:
        dl_dir = tmp_path / "downloads"
        dl_dir.mkdir()
        st_dir = tmp_path / "staging"
        st_dir.mkdir()
        mock_config.get_game_download_dir.return_value = dl_dir
        mock_config.get_game_staging_dir.return_value = st_dir

        watcher._watch_game_dirs("test_game")
        assert len(watcher.monitors) == 2

        # Simulate staging event
        mock_file = MagicMock()
        mock_file.get_path.return_value = str(
            st_dir / "New_Mod_00000000-0000-4000-8000-000000000123"
        )
        with patch.object(watcher, "_trigger_changed") as mock_trigger:
            watcher._on_staging_root_changed(
                MagicMock(), mock_file, MagicMock(), Gio.FileMonitorEvent.CREATED, "test_game"
            )
            mock_trigger.assert_called_once()

    watcher.stop()
    assert len(watcher.monitors) == 0


@pytest.mark.gui
def test_mod_details_staging_watcher_lifecycle(tmp_path: Path, monkeypatch) -> None:
    from gi.repository import Gio

    from dunamodmanager.gui.mod_details import ModDetailsPane
    from dunamodmanager.gui.models import ModItem

    mod_dir = tmp_path / "staging" / "Mod_00000000-0000-4000-8000-000000000001"
    mod_dir.mkdir(parents=True)
    sub_dir = mod_dir / "r6" / "scripts"
    sub_dir.mkdir(parents=True)
    (sub_dir / "mod.reds").write_text("content")

    pane = ModDetailsPane()
    item = ModItem(
        mod_uid="00000000-0000-4000-8000-000000000001", title="Mod 1", active_status="Staged"
    )

    monkeypatch.setattr(
        "dunamodmanager.gui.mod_details.staging_watcher.run_in_background",
        lambda task, on_success: on_success(task()),
    )
    # Observe directory subscriptions and cancellation through Gio.
    from unittest.mock import MagicMock

    directories = {str(path): MagicMock() for path in (mod_dir, sub_dir.parent, sub_dir)}
    file_for_path = MagicMock(side_effect=directories.__getitem__)
    monkeypatch.setattr(Gio.File, "new_for_path", file_for_path)
    try:
        pane._start_staging_watcher(mod_dir, item)
        assert {call.args[0] for call in file_for_path.call_args_list} == directories.keys()
        pane._start_staging_watcher(mod_dir, item)
        for directory in directories.values():
            directory.monitor_directory.assert_called_once_with(Gio.FileMonitorFlags.NONE, None)
            monitor = directory.monitor_directory.return_value
            monitor.connect.assert_called_once()
            assert monitor.connect.call_args.args[0] == "changed"
            monitor.cancel.assert_not_called()

        pane._stop_staging_watcher()
        for directory in directories.values():
            monitor = directory.monitor_directory.return_value
            monitor.disconnect.assert_called_once_with(monitor.connect.return_value)
            monitor.cancel.assert_called_once_with()

        # A stopped watcher may subscribe to the same mod again.
        pane._start_staging_watcher(mod_dir, item)
        assert file_for_path.call_count == 2 * len(directories)
    finally:
        pane.cleanup()


def test_extract_zip_members_rejects_existing_destination_symlink(tmp_path: Path) -> None:
    import zipfile

    from dunamodmanager.core.archive import _extract_zip_members

    archive_path = tmp_path / "payload.zip"
    with zipfile.ZipFile(archive_path, "w") as zf:
        zf.writestr("nested/item.txt", "new-content")

    outside = tmp_path / "outside.txt"
    outside.write_text("preserve", encoding="utf-8")
    target_dir = tmp_path / "stage"
    (target_dir / "nested").mkdir(parents=True)
    (target_dir / "nested" / "item.txt").symlink_to(outside)

    with zipfile.ZipFile(archive_path, "r") as zf:
        with pytest.raises(ValueError, match="Path traversal detected"):
            _extract_zip_members(zf, target_dir)

    assert outside.read_text(encoding="utf-8") == "preserve"
