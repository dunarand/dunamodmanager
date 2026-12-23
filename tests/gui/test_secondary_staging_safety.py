"""Safety tests for reversible secondary staging cleanup and fallback trash."""

from __future__ import annotations

import errno
from pathlib import Path
from unittest.mock import patch

import pytest

from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.models import DeploymentRule
from dunamodmanager.gui.utils import secondary_staging


def test_secondary_staging_clean_restores_files_on_save_failure_and_preserves_trash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Failed save rolls back quarantined files; successful clean uses unique trash names."""
    staging_parent = tmp_path / "sec_staging"
    staging_dir = staging_parent / "sample_game"
    trash_dir = staging_parent / ".trash"
    staging_dir.mkdir(parents=True)
    trash_dir.mkdir(parents=True)

    user_file = staging_dir / "valuable_user_file.txt"
    user_file.write_text("USER_DATA", encoding="utf-8")
    prior_trash = trash_dir / "valuable_user_file.txt_1000"
    prior_trash.write_text("PREVIOUS_TRASH_DATA", encoding="utf-8")

    plugin = BaseGamePlugin(
        game_id="sample_game",
        domain_name="sample_game",
        display_name="Sample Game",
        deployment_rules=[DeploymentRule(pattern="**", strategy="hardlink")],
    )
    suggestion = secondary_staging.SecondaryStagingSuggestion(
        mount=tmp_path,
        path=staging_dir,
        directory_state="populated",
    )

    class _FailingDialog:
        def __init__(self, *_a, **_k) -> None:
            self._cb = None

        def set_body_use_markup(self, _v: bool) -> None:
            pass

        def add_response(self, *_a) -> None:
            pass

        def set_response_appearance(self, *_a) -> None:
            pass

        def set_default_response(self, *_a) -> None:
            pass

        def set_close_response(self, *_a) -> None:
            pass

        def choose(self, _parent, _cancel, callback) -> None:
            callback(self, "clean")

    def _run_sync(task, on_success, on_error):
        try:
            on_success(task())
        except Exception as err:
            on_error(err)

    monkeypatch.setattr(secondary_staging, "run_in_background", _run_sync)
    monkeypatch.setattr(secondary_staging.Adw.AlertDialog, "new", lambda h, b: _FailingDialog(h, b))

    def _fail_save(_p):
        raise OSError(errno.ENOSPC, "No space left on device")

    # 1. ENOSPC during save_plugin leaves user_file and prior_trash completely intact
    with (
        patch.object(secondary_staging.plugin_registry, "save_plugin", side_effect=_fail_save),
        patch.object(
            secondary_staging.Gio.File,
            "new_for_path",
            side_effect=OSError("trash unavailable"),
        ),
    ):
        secondary_staging.present_secondary_staging(None, plugin, suggestion)

    assert user_file.read_text(encoding="utf-8") == "USER_DATA"
    assert prior_trash.read_text(encoding="utf-8") == "PREVIOUS_TRASH_DATA"
    assert plugin.staging_root is None

    # 2. Successful save with Gio.File.trash failing keeps unique entry and preserves prior_trash
    with (
        patch.object(secondary_staging.plugin_registry, "save_plugin", return_value=tmp_path / "x"),
        patch.object(
            secondary_staging.Gio.File,
            "new_for_path",
            side_effect=OSError("trash unavailable"),
        ),
    ):
        secondary_staging.present_secondary_staging(None, plugin, suggestion)

    assert not user_file.exists()
    assert prior_trash.read_text(encoding="utf-8") == "PREVIOUS_TRASH_DATA"
    trashed_copies = [p for p in trash_dir.iterdir() if p != prior_trash]
    assert len(trashed_copies) == 1
    assert trashed_copies[0].read_text(encoding="utf-8") == "USER_DATA"
