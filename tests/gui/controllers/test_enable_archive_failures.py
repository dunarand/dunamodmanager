import errno
import os
import zipfile
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import rarfile

from dunamodmanager.core import archive
from dunamodmanager.core.config import config
from dunamodmanager.core.i18n import translate
from dunamodmanager.core.models import ModStatus
from dunamodmanager.gui.main_window import MainWindow
from tests.integration.identity_helpers import local_mod_identity


def run_synchronously(task, on_success, on_error=None, *, heavy=False):
    try:
        result = task()
    except Exception as error:
        if on_error is None:
            raise
        on_error(error)
    else:
        on_success(result)


@pytest.mark.parametrize(
    ("failure", "guidance", "companion"),
    [
        ("missing_extractor", "Install unrar or bsdtar", None),
        ("damaged", "Re-download the archive", None),
        ("damaged_rar", "Re-download the archive", None),
        ("disk_full", "Free up disk space", None),
        ("access_denied", "Permission denied", None),
        ("damaged", "Re-download the archive", "simple"),
        ("damaged", "Re-download the archive", "fomod"),
    ],
)
def test_enable_reports_staging_failure_and_preserves_other_results(
    test_plugin, monkeypatch, failure, guidance, companion
):
    from gi.repository import Adw, GLib

    game = test_plugin.domain_name
    game_root = test_plugin.deployment_root
    downloads = config.get_game_download_dir(game)
    downloads.mkdir(parents=True, exist_ok=True)
    config.dependency_check_on_deploy = "off"
    with monkeypatch.context() as startup:
        startup.setattr(MainWindow, "load_mods_from_db", lambda *args, **kwargs: None)
        window = MainWindow()
    db = window.manager.db
    shown_dialogs = []
    toasts = []
    progress = {}
    monkeypatch.setattr(
        Adw.AlertDialog, "present", lambda dialog, parent=None: shown_dialogs.append(dialog)
    )
    monkeypatch.setattr(window, "show_toast", toasts.append)
    monkeypatch.setattr(window, "finish_batch_task", progress.__setitem__)
    monkeypatch.setattr(
        "dunamodmanager.gui.controllers.mod_actions.lifecycle.run_in_background",
        run_synchronously,
    )
    monkeypatch.setattr(
        "dunamodmanager.gui.controllers.mod_sync.run_in_background", run_synchronously
    )

    def add_download(title, path):
        mod_uid = local_mod_identity(db, game).mod_uid
        db.save_local_file(game, mod_uid, path.name, ModStatus.DOWNLOADED)
        db.save_mod_metadata(game, mod_uid, {"name": title})
        return mod_uid

    def write_zip(path, *members):
        with zipfile.ZipFile(path, "w") as handle:
            for member in members:
                handle.writestr(member, "payload")

    is_rar = failure in {"missing_extractor", "damaged_rar"}
    failed_path = downloads / ("broken.rar" if is_rar else "broken.zip")
    if failure == "missing_extractor":
        failed_path.write_bytes(b"Rar!\x1a\x07\x00")
        member = rarfile.RarInfo()
        member.filename = "failed.txt"
        member.file_size = 7
        reader = MagicMock()
        reader.__enter__.return_value = reader
        reader.infolist.return_value = [member]
        reader.open.side_effect = rarfile.RarCannotExec("Cannot find working tool")
        monkeypatch.setattr(archive, "open_rar", lambda *args, **kwargs: reader)
    elif failure == "damaged":
        failed_path.write_bytes(b"PK\x03\x04truncated")
    elif failure == "damaged_rar":
        failed_path.write_bytes(b"Rar!\x1a\x07\x00bad header")
    else:
        write_zip(failed_path, "partial.txt", "failed.txt")
        error_number = errno.ENOSPC if failure == "disk_full" else errno.EACCES

        def open_member(path, mode, *args, **kwargs):
            if mode == "wb" and Path(path).name == "failed.txt":
                assert (Path(path).parent / "partial.txt").read_text() == "payload"
                raise OSError(error_number, os.strerror(error_number), path)
            return open(path, mode, *args, **kwargs)

        monkeypatch.setattr(archive, "open", open_member, raising=False)

    failed_uid = add_download("Failed <Mod>", failed_path)
    original_bytes = failed_path.read_bytes()
    good_uid = None
    if companion:
        good_path = downloads / "working.zip"
        if companion == "fomod":
            with zipfile.ZipFile(good_path, "w") as handle:
                handle.writestr("source.txt", "payload")
                handle.writestr(
                    "fomod/ModuleConfig.xml",
                    '<config><installSteps><installStep name="Install">'
                    '<group name="Files" type="SelectExactlyOne"><plugin name="Core">'
                    '<typeDescriptor><type name="Required"/></typeDescriptor>'
                    '<files><file source="source.txt" destination="working.txt"/></files>'
                    "</plugin></group></installStep></installSteps></config>",
                )
        else:
            write_zip(good_path, "working.txt")
        good_uid = add_download("Working Mod", good_path)

    window.refresh_mods()
    failed = window.get_mod_item_by_id(failed_uid)
    assert failed is not None
    good = window.get_mod_item_by_id(good_uid) if good_uid else None
    if companion:
        assert good is not None
        window.selection_model.select_all()
        assert set(window._get_selected_mods()) == {failed, good}

    action = window.lookup_action("enable_mod")
    action.activate(GLib.Variant.new_string("BATCH" if companion else failed.group_id))

    if companion == "fomod":
        from gi.repository import Gtk

        from dunamodmanager.gui.fomod_dialog import FOMODInstallerDialog

        (wizard,) = [
            dialog
            for dialog in Gtk.Window.get_toplevels()
            if isinstance(dialog, FOMODInstallerDialog) and dialog.get_transient_for() == window
        ]
        assert len(shown_dialogs) == 1
        wizard.btn_next.emit("clicked")

    assert failed.active_status == ModStatus.DOWNLOADED
    assert db.get_local_file_status(game, failed_path.name) == ModStatus.DOWNLOADED
    assert failed_path.read_bytes() == original_bytes
    assert not (game_root / "failed.txt").exists()
    assert not (game_root / "partial.txt").exists()
    staging_root = config.get_game_staging_dir(game)
    staged_dirs = list(staging_root.iterdir())
    if companion:
        assert good is not None
        assert good.active_status == ModStatus.ENABLED
        assert db.get_local_file_status(game, good_path.name) == ModStatus.ENABLED
        assert (game_root / "working.txt").read_text() == "payload"
        assert len(staged_dirs) == 1
        assert (staged_dirs[0] / ".dmm_staged").read_text() == good_path.name
        assert progress["staging"] == translate(
            "ui.controllers.mod_actions.lifecycle.batch_task.staging_progress", count=1, total=2
        )
        if companion == "simple":
            assert progress["enabling"] == translate(
                "ui.controllers.mod_actions.lifecycle.batch_task.enabling_progress",
                count=1,
                total=1,
            )
            assert toasts[-1] == "Enabled 1 mod"
    else:
        assert not staged_dirs
        assert "enabling" not in progress

    assert len(shown_dialogs) == 1, toasts
    dialog = shown_dialogs[0]
    assert not dialog.get_body_use_markup()
    body = dialog.get_body()
    assert failed.title in body
    assert failed_path.name in body
    assert guidance in body
