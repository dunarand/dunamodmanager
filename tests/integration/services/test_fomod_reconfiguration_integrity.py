"""Integration tests for FOMOD installer choices, reconfiguration, and recovery."""

from __future__ import annotations

import errno
import json
import subprocess
import sys
import zipfile
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import gi
import pytest

from dunamodmanager.core.config import config
from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.fomod import (
    FOMOD_OUTPUTS_MANIFEST,
    MissingFOMODSourceError,
    evaluate_dependencies,
    evaluate_fomod_configuration,
    parse_fomod,
)
from dunamodmanager.core.manager import ModManager
from dunamodmanager.core.models.enums import ModStatus
from dunamodmanager.core.models.recipe import RecipeType, StagingRecipe
from dunamodmanager.core.plugins.models import DeploymentManifest, DeploymentRule
from dunamodmanager.core.services.staging_recipe_service import StagingRecipeService
from dunamodmanager.core.staging import get_mod_staging_dir
from dunamodmanager.gui.controllers.mod_actions import lifecycle
from dunamodmanager.gui.fomod_dialog import FOMODInstallerDialog
from dunamodmanager.gui.models import ModItem
from tests.gui.controllers.helpers import DummyLifecycleController

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gtk  # noqa: E402

pytestmark = pytest.mark.gui

_present_window = Gtk.Window.present


def _sync_dispatch(task, on_success=None, on_error=None, **_kwargs):
    try:
        result = task()
    except Exception as error:
        if on_error is None:
            raise
        on_error(error)
    else:
        if on_success is not None:
            on_success(result)


def _standard_module_xml(
    *,
    group_type: str = "SelectExactlyOne",
    extra_group_xml: str = "",
    version_gate: str | None = None,
) -> str:
    version_pattern = ""
    if version_gate is not None:
        version_pattern = f"""
        <pattern>
          <dependencies operator="And">
            <gameDependency version="{version_gate}" />
          </dependencies>
          <files>
            <file source="v.dat" destination="mods/v.dat" />
          </files>
        </pattern>
        """
    return f"""<?xml version="1.0" encoding="utf-8"?>
<config>
  <moduleName>Synthetic Installer</moduleName>
  <requiredInstallFiles>
    <file source="base.dat" destination="mods/base.dat" />
  </requiredInstallFiles>
  <installSteps order="Explicit">
    <installStep name="Pick">
      <optionalFileGroups order="Explicit">
        <group name="Primary" type="{group_type}">
          <plugins order="Explicit">
            <plugin name="One">
              <conditionFlags><flag name="choice">a</flag></conditionFlags>
              <files><file source="a.dat" destination="mods/a.dat" /></files>
            </plugin>
            <plugin name="Two">
              <conditionFlags><flag name="choice">b</flag></conditionFlags>
              <files><file source="b.dat" destination="mods/b.dat" /></files>
            </plugin>
          </plugins>
        </group>
        {extra_group_xml}
      </optionalFileGroups>
    </installStep>
  </installSteps>
  <conditionalFileInstalls>
    <patterns>
      <pattern>
        <dependencies operator="And">
          <flagDependency flag="choice" value="a" />
        </dependencies>
        <files><file source="x.dat" destination="mods/x.dat" /></files>
      </pattern>
      <pattern>
        <dependencies operator="And">
          <flagDependency flag="choice" value="b" />
        </dependencies>
        <files><file source="y.dat" destination="mods/y.dat" /></files>
      </pattern>
      <pattern>
        <dependencies operator="And">
          <fileDependency file="ready.txt" state="Active" />
        </dependencies>
        <files><file source="z.dat" destination="mods/z.dat" /></files>
      </pattern>
      {version_pattern}
    </patterns>
  </conditionalFileInstalls>
</config>
"""


def _write_synthetic_archive(
    archive_path: Path,
    *,
    xml: str | None = None,
    omit: set[str] | None = None,
) -> Path:
    omitted = omit or set()
    files: dict[str, bytes] = {
        "fomod/ModuleConfig.xml": (xml or _standard_module_xml()).encode("utf-8"),
        "base.dat": b"BASE",
        "a.dat": b"A",
        "b.dat": b"B",
        "c.dat": b"C",
        "d.dat": b"D",
        "x.dat": b"X",
        "y.dat": b"Y",
        "z.dat": b"Z",
        "v.dat": b"V",
    }
    archive_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(archive_path, "w") as zf:
        for name, data in files.items():
            if name not in omitted:
                zf.writestr(name, data)
    return archive_path


def _setup_controller(
    monkeypatch: pytest.MonkeyPatch, manager: ModManager, game_name: str
) -> tuple[DummyLifecycleController, Gtk.Window]:
    Adw.init()
    monkeypatch.setattr(Gtk.Window, "present", _present_window)
    window = Gtk.Window()
    window.spinner = MagicMock()
    ctrl = DummyLifecycleController(manager, window)
    ctrl.schedule_collision_check = MagicMock()
    ctrl._lifecycle_context_current = lambda _g: True  # type: ignore[method-assign]
    window._process_fomod_queue = ctrl._process_fomod_queue
    window._check_structure_and_enable = MagicMock()
    window._do_enable_items = MagicMock()
    window._refresh_item_inplace = MagicMock()
    monkeypatch.setattr(lifecycle, "run_in_background", _sync_dispatch)
    return ctrl, window


def _drive_dialog(
    window: Gtk.Window,
    selections_by_group_idx: dict[int, list[str]],
    *,
    cancel: bool = False,
) -> FOMODInstallerDialog:
    dialogs = [
        d
        for d in Gtk.Window.get_toplevels()
        if isinstance(d, FOMODInstallerDialog) and d.get_transient_for() is window
    ]
    assert len(dialogs) == 1
    dialog = dialogs[0]
    if cancel:
        dialog._on_cancel()
        return dialog
    step = dialog.fomod_config.steps[dialog.current_step_idx]
    for g_idx, desired_names in selections_by_group_idx.items():
        group = step.groups[g_idx]
        buttons = dialog._group_checkbuttons_by_idx[g_idx]
        if group.is_single_choice:
            for p_idx, plugin in enumerate(group.plugins):
                if plugin.name in desired_names and not buttons[p_idx].get_active():
                    buttons[p_idx].set_active(True)
        else:
            # First clear any unwanted active checkboxes, then activate in exact requested order.
            for p_idx, plugin in enumerate(group.plugins):
                if plugin.name not in desired_names and buttons[p_idx].get_active():
                    buttons[p_idx].set_active(False)
            plugins_by_name = {p.name: i for i, p in enumerate(group.plugins)}
            for name in desired_names:
                p_idx = plugins_by_name[name]
                if buttons[p_idx].get_active():
                    buttons[p_idx].set_active(False)
                buttons[p_idx].set_active(True)
    dialog._finish_installation()
    return dialog


def _snapshot_tree(root: Path) -> dict[str, bytes]:
    if not root.exists():
        return {}
    return {
        p.relative_to(root).as_posix(): p.read_bytes()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def _payload_files(root: Path) -> dict[str, bytes]:
    return {
        rel: data
        for rel, data in _snapshot_tree(root).items()
        if not any(part.startswith(".dmm_") for part in rel.split("/"))
    }


def _prepare_mod(
    isolated_db: DatabaseManager,
    test_plugin: Any,
    register_test_mod: Any,
    *,
    strategy: str = "copy",
    xml: str | None = None,
    omit: set[str] | None = None,
    filename: str = "synthetic_fomod.zip",
    title: str = "Synthetic FOMOD",
) -> tuple[str, str, ModItem, Path, Path]:
    domain = test_plugin.domain_name
    test_plugin.deployment_rules = [DeploymentRule(pattern="**", strategy=strategy)]
    isolated_db.profiles.ensure_default_profile(domain)
    mod_uid = register_test_mod(isolated_db, game=domain)
    isolated_db.save_mod_metadata(domain, mod_uid, {"name": title})
    archive_path = _write_synthetic_archive(
        config.get_game_download_dir(domain) / filename, xml=xml, omit=omit
    )
    isolated_db.save_downloaded_archive(
        domain, mod_uid, "file-1", filename, archive_path.stat().st_size, "synthetic-md5"
    )
    isolated_db.save_local_file(domain, mod_uid, filename, ModStatus.DOWNLOADED)
    item = ModItem(mod_uid=mod_uid, title=title, active_file_name=filename)
    staging_dir = get_mod_staging_dir(domain, mod_uid, title, file_name=filename)
    return domain, mod_uid, item, archive_path, staging_dir


@pytest.mark.parametrize("strategy", ["copy", "symlink"])
def test_rerun_deploys_updated_selection_and_removes_on_disable(
    isolated_db: DatabaseManager,
    test_plugin: Any,
    register_test_mod: Any,
    monkeypatch: pytest.MonkeyPatch,
    strategy: str,
) -> None:
    domain, mod_uid, item, archive_path, staging_dir = _prepare_mod(
        isolated_db, test_plugin, register_test_mod, strategy=strategy
    )
    game_root = test_plugin.deployment_root

    with ModManager(db=isolated_db) as manager:
        manager.stage_mod(domain, mod_uid, item.title, item.active_file_name)
        ctrl, window = _setup_controller(monkeypatch, manager, domain)
        try:
            # First install: One
            ctrl._process_fomod_queue(domain, [item], [])
            _drive_dialog(window, {0: ["One"]})

            assert _payload_files(staging_dir) == {
                "mods/base.dat": b"BASE",
                "mods/a.dat": b"A",
                "mods/x.dat": b"X",
            }
            assert _snapshot_tree(game_root) == {
                "mods/base.dat": b"BASE",
                "mods/a.dat": b"A",
                "mods/x.dat": b"X",
            }
            assert (staging_dir / ".dmm_staged").read_text(encoding="utf-8") == archive_path.name

            # Rerun: Two
            ctrl.rerun_fomod_installer(domain, item)
            _drive_dialog(window, {0: ["Two"]})

            expected_two = {
                "mods/base.dat": b"BASE",
                "mods/b.dat": b"B",
                "mods/y.dat": b"Y",
            }
            assert _payload_files(staging_dir) == expected_two
            assert _snapshot_tree(game_root) == expected_two
            assert (staging_dir / ".dmm_staged").read_text(encoding="utf-8") == archive_path.name
            manifest = DeploymentManifest.load(staging_dir / ".dmm_manifest.json")
            assert manifest is not None
            assert {r.rel_path for r in manifest.deployed_files} == set(expected_two)

            recipe = manager.resolve_staging_recipe(
                domain, mod_uid, title=item.title, file_name=item.active_file_name
            )
            assert recipe is not None
            assert recipe.fomod_selections == {"Pick": ["Two"]}
            assert recipe.fomod_flags == {"choice": "b"}

            # Repeated rerun: Two -> One -> Two
            ctrl.rerun_fomod_installer(domain, item)
            _drive_dialog(window, {0: ["One"]})
            assert set(_snapshot_tree(game_root)) == {"mods/base.dat", "mods/a.dat", "mods/x.dat"}

            ctrl.rerun_fomod_installer(domain, item)
            _drive_dialog(window, {0: ["Two"]})
            assert _snapshot_tree(game_root) == expected_two

            # Disable removes every deployed file.
            manager.disable_mod(domain, mod_uid, item.title, item.active_file_name)
            assert _snapshot_tree(game_root) == {}

            # Enable again retains Two.
            manager.enable_mod(domain, mod_uid, item.title, item.active_file_name)
            assert _snapshot_tree(game_root) == expected_two
        finally:
            window.destroy()


def test_rerun_without_existing_recipe_deploys_selected_mapped_payload_only(
    isolated_db: DatabaseManager,
    test_plugin: Any,
    register_test_mod: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    domain, mod_uid, item, _archive_path, staging_dir = _prepare_mod(
        isolated_db, test_plugin, register_test_mod, strategy="copy"
    )
    game_root = test_plugin.deployment_root

    with ModManager(db=isolated_db) as manager:
        manager.stage_mod(domain, mod_uid, item.title, item.active_file_name)
        assert manager.resolve_staging_recipe(domain, mod_uid) is None
        ctrl, window = _setup_controller(monkeypatch, manager, domain)
        try:
            ctrl.rerun_fomod_installer(domain, item)
            _drive_dialog(window, {0: ["Two"]})

            expected = {
                "mods/base.dat": b"BASE",
                "mods/b.dat": b"B",
                "mods/y.dat": b"Y",
            }
            assert _payload_files(staging_dir) == expected
            assert _snapshot_tree(game_root) == expected
            assert not (game_root / "fomod" / "ModuleConfig.xml").exists()
            assert not (game_root / "a.dat").exists()
        finally:
            window.destroy()


def test_rerun_preserves_staged_user_edits_and_additions_across_outcomes(
    isolated_db: DatabaseManager,
    test_plugin: Any,
    register_test_mod: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    domain, mod_uid, item, _archive_path, staging_dir = _prepare_mod(
        isolated_db, test_plugin, register_test_mod, strategy="copy"
    )
    with ModManager(db=isolated_db) as manager:
        manager.stage_mod(domain, mod_uid, item.title, item.active_file_name)
        ctrl, window = _setup_controller(monkeypatch, manager, domain)
        try:
            ctrl._process_fomod_queue(domain, [item], [])
            _drive_dialog(window, {0: ["One"]})

            (staging_dir / "mods" / "base.dat").write_bytes(b"edited")
            (staging_dir / "mods" / "user.ini").write_bytes(b"custom")

            # Unchanged rerun preserves both edit and addition.
            ctrl.rerun_fomod_installer(domain, item)
            _drive_dialog(window, {0: ["One"]})
            assert (staging_dir / "mods" / "base.dat").read_bytes() == b"edited"
            assert (staging_dir / "mods" / "user.ini").read_bytes() == b"custom"

            # Cancel rerun preserves both edit and addition.
            ctrl.rerun_fomod_installer(domain, item)
            _drive_dialog(window, {}, cancel=True)
            assert (staging_dir / "mods" / "base.dat").read_bytes() == b"edited"
            assert (staging_dir / "mods" / "user.ini").read_bytes() == b"custom"

            # Failed save rolls back and preserves both edit and addition with no leftover temps.
            real_save = manager.save_staging_recipe

            def fail_save(_recipe):
                raise OSError(errno.ENOSPC, "No space left on device")

            monkeypatch.setattr(manager, "save_staging_recipe", fail_save)
            ctrl.rerun_fomod_installer(domain, item)
            _drive_dialog(window, {0: ["Two"]})
            assert (staging_dir / "mods" / "base.dat").read_bytes() == b"edited"
            assert (staging_dir / "mods" / "user.ini").read_bytes() == b"custom"
            assert (staging_dir / "mods" / "a.dat").read_bytes() == b"A"
            assert not (staging_dir / "mods" / "b.dat").exists()
            siblings = {p.name for p in staging_dir.parent.iterdir()}
            assert siblings == {staging_dir.name}

            # Changed rerun succeeds and carries forward edit and addition.
            monkeypatch.setattr(manager, "save_staging_recipe", real_save)
            ctrl.rerun_fomod_installer(domain, item)
            _drive_dialog(window, {0: ["Two"]})
            assert (staging_dir / "mods" / "base.dat").read_bytes() == b"edited"
            assert (staging_dir / "mods" / "user.ini").read_bytes() == b"custom"
            assert (staging_dir / "mods" / "b.dat").read_bytes() == b"B"
            assert (staging_dir / "mods" / "y.dat").read_bytes() == b"Y"
            assert not (staging_dir / "mods" / "a.dat").exists()
            assert not (staging_dir / "mods" / "x.dat").exists()
        finally:
            window.destroy()


@pytest.mark.parametrize("start_enabled", [True, False])
def test_missing_archive_protects_installed_fomod_payload_and_edits(
    isolated_db: DatabaseManager,
    test_plugin: Any,
    register_test_mod: Any,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    start_enabled: bool,
) -> None:
    domain, mod_uid, item, archive_path, staging_dir = _prepare_mod(
        isolated_db, test_plugin, register_test_mod, strategy="copy"
    )
    game_root = test_plugin.deployment_root

    with ModManager(db=isolated_db) as manager:
        manager.stage_mod(domain, mod_uid, item.title, item.active_file_name)
        ctrl, window = _setup_controller(monkeypatch, manager, domain)
        try:
            ctrl._process_fomod_queue(domain, [item], [])
            _drive_dialog(window, {0: ["One"]})
            if not start_enabled:
                manager.disable_mod(domain, mod_uid, item.title, item.active_file_name)
            (staging_dir / "mods" / "base.dat").write_bytes(b"edited")
            (staging_dir / "mods" / "user.ini").write_bytes(b"custom")
            existing = manager.resolve_staging_recipe(
                domain, mod_uid, title=item.title, file_name=item.active_file_name
            )
            assert existing is not None

            # Remove archive from downloads after confirming inventory visibility.
            assert len(manager.get_local_mods(domain)) == 1
            moved_archive = tmp_path / "removed.zip"
            archive_path.rename(moved_archive)

            # Additive exclusion with missing archive removes only x.dat and preserves edits.
            excl_recipe = StagingRecipe(
                game_id=domain,
                mod_uid=mod_uid,
                variant_key=existing.variant_key,
                profile_id=existing.profile_id,
                recipe_type=RecipeType.HYBRID,
                fomod_selections=dict(existing.fomod_selections or {}),
                fomod_flags=dict(existing.fomod_flags),
                fomod_group_selections=(
                    [dict(e) for e in existing.fomod_group_selections]
                    if existing.fomod_group_selections is not None
                    else None
                ),
                excluded_patterns=["mods/x.dat"],
                source_archive_name=item.active_file_name,
            )
            manager.apply_and_save_recipe(
                excl_recipe,
                staging_dir,
                None,
                title=item.title,
                file_name=item.active_file_name,
                deploy=False,
            )
            assert (staging_dir / "mods" / "base.dat").read_bytes() == b"edited"
            assert (staging_dir / "mods" / "a.dat").read_bytes() == b"A"
            assert (staging_dir / "mods" / "user.ini").read_bytes() == b"custom"
            assert not (staging_dir / "mods" / "x.dat").exists()

            expected_status = ModStatus.ENABLED if start_enabled else ModStatus.DISABLED
            assert isolated_db.get_local_file_status(domain, item.active_file_name) == (
                expected_status
            )
            if start_enabled:
                assert not (game_root / "mods" / "x.dat").exists()
                assert (game_root / "mods" / "a.dat").read_bytes() == b"A"

            # Changing FOMOD selections with missing archive must refuse without mutation.
            before_staging = _payload_files(staging_dir)
            changed_recipe = StagingRecipe(
                game_id=domain,
                mod_uid=mod_uid,
                variant_key=existing.variant_key,
                profile_id=existing.profile_id,
                recipe_type=RecipeType.FOMOD,
                fomod_selections={"Pick": ["Two"]},
                fomod_flags={"choice": "b"},
                source_archive_name=item.active_file_name,
            )
            with pytest.raises(FileNotFoundError, match="Source archive is required"):
                manager.apply_and_save_recipe(
                    changed_recipe,
                    staging_dir,
                    None,
                    title=item.title,
                    file_name=item.active_file_name,
                    deploy=False,
                )
            assert _payload_files(staging_dir) == before_staging

            # Direct apply_recipe_to_staging on an installed FOMOD tree must refuse.
            with pytest.raises(ValueError, match="already-installed"):
                StagingRecipeService(isolated_db, manager).apply_recipe_to_staging(
                    staging_dir, changed_recipe
                )
            assert _payload_files(staging_dir) == before_staging

            # Restoring the archive returns the mod cleanly to local inventory.
            moved_archive.rename(archive_path)
            assert len(manager.get_local_mods(domain)) == 1
        finally:
            window.destroy()


def test_same_named_options_in_different_groups_round_trip_and_flag_ambiguity(
    isolated_db: DatabaseManager,
    test_plugin: Any,
    register_test_mod: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    extra_group = """
        <group name="Secondary" type="SelectExactlyOne">
          <plugins order="Explicit">
            <plugin name="One">
              <files><file source="c.dat" destination="mods/c.dat" /></files>
            </plugin>
            <plugin name="Other">
              <files><file source="d.dat" destination="mods/d.dat" /></files>
            </plugin>
          </plugins>
        </group>
    """
    xml = _standard_module_xml(extra_group_xml=extra_group)
    domain, mod_uid, item, archive_path, staging_dir = _prepare_mod(
        isolated_db, test_plugin, register_test_mod, xml=xml
    )

    with ModManager(db=isolated_db) as manager:
        manager.stage_mod(domain, mod_uid, item.title, item.active_file_name)
        ctrl, window = _setup_controller(monkeypatch, manager, domain)
        try:
            ctrl._process_fomod_queue(domain, [item], [])
            _drive_dialog(window, {0: ["One"], 1: ["Other"]})

            assert set(_payload_files(staging_dir)) == {
                "mods/base.dat",
                "mods/a.dat",
                "mods/d.dat",
                "mods/x.dat",
            }
            saved = manager.resolve_staging_recipe(
                domain, mod_uid, title=item.title, file_name=item.active_file_name
            )
            assert saved is not None
            assert saved.fomod_group_selections is not None

            # Replay via reextract_and_apply_recipe yields identical a/d payload.
            StagingRecipeService(isolated_db, manager).reextract_and_apply_recipe(
                staging_dir, archive_path, recipe=saved, existing_recipe=saved
            )
            assert set(_payload_files(staging_dir)) == {
                "mods/base.dat",
                "mods/a.dat",
                "mods/d.dat",
                "mods/x.dat",
            }

            # Reopen dialog with saved recipe and confirm pre-selected groups match.
            ctrl.rerun_fomod_installer(domain, item)
            dialogs = [
                d
                for d in Gtk.Window.get_toplevels()
                if isinstance(d, FOMODInstallerDialog) and d.get_transient_for() is window
            ]
            assert len(dialogs) == 1
            reopened = dialogs[0]
            assert [p.name for p in reopened._group_selections[0][0]] == ["One"]
            assert [p.name for p in reopened._group_selections[0][1]] == ["Other"]
            reopened._on_cancel()

            # Switch combination to Two + One (b/c/y).
            ctrl.rerun_fomod_installer(domain, item)
            _drive_dialog(window, {0: ["Two"], 1: ["One"]})
            assert set(_payload_files(staging_dir)) == {
                "mods/base.dat",
                "mods/b.dat",
                "mods/c.dat",
                "mods/y.dat",
            }

            # Legacy flattened recipe without group identifiers is flagged for review.
            legacy = StagingRecipe(
                game_id=domain,
                mod_uid=mod_uid,
                recipe_type=RecipeType.FOMOD,
                fomod_selections={"Pick": ["One", "Other"]},
            )
            fomod_cfg = parse_fomod(staging_dir)
            assert fomod_cfg is not None
            drift = StagingRecipeService(isolated_db, manager).evaluate_update_drift(
                legacy, [], fomod_cfg
            )
            assert drift.has_drift is True
            assert drift.is_applicable is False
            assert any(
                "ambiguous" in note.lower() or "multiple groups" in note.lower()
                for note in drift.notes
            )
        finally:
            window.destroy()


@pytest.mark.parametrize(
    ("click_order", "expected_flag", "expected_cond"),
    [
        (["Two", "One"], "a", "mods/x.dat"),
        (["One", "Two"], "b", "mods/y.dat"),
    ],
)
def test_multiselect_selection_order_preserves_flag_precedence_on_replay(
    isolated_db: DatabaseManager,
    test_plugin: Any,
    register_test_mod: Any,
    monkeypatch: pytest.MonkeyPatch,
    click_order: list[str],
    expected_flag: str,
    expected_cond: str,
) -> None:
    xml = _standard_module_xml(group_type="SelectAny")
    domain, mod_uid, item, archive_path, staging_dir = _prepare_mod(
        isolated_db, test_plugin, register_test_mod, xml=xml
    )

    with ModManager(db=isolated_db) as manager:
        manager.stage_mod(domain, mod_uid, item.title, item.active_file_name)
        ctrl, window = _setup_controller(monkeypatch, manager, domain)
        try:
            ctrl._process_fomod_queue(domain, [item], [])
            _drive_dialog(window, {0: click_order})

            expected_files = {"mods/base.dat", "mods/a.dat", "mods/b.dat", expected_cond}
            assert set(_payload_files(staging_dir)) == expected_files
            saved = manager.resolve_staging_recipe(
                domain, mod_uid, title=item.title, file_name=item.active_file_name
            )
            assert saved is not None
            assert saved.fomod_flags["choice"] == expected_flag

            # Replay via reextract preserves exact order and flag precedence.
            StagingRecipeService(isolated_db, manager).reextract_and_apply_recipe(
                staging_dir, archive_path, recipe=saved, existing_recipe=saved
            )
            assert set(_payload_files(staging_dir)) == expected_files

            # Legacy flattened list order also preserves flag precedence.
            fomod_cfg = parse_fomod(staging_dir)
            assert fomod_cfg is not None
            legacy_eval = evaluate_fomod_configuration(
                fomod_cfg,
                legacy_selections={"Pick": click_order},
            )
            assert legacy_eval.flags["choice"] == expected_flag
        finally:
            window.destroy()


@pytest.mark.parametrize(
    ("omitted_file", "should_fail"),
    [
        ("a.dat", True),
        ("base.dat", True),
        ("b.dat", False),
    ],
)
def test_missing_fomod_source_validation_blocks_incomplete_installs(
    isolated_db: DatabaseManager,
    test_plugin: Any,
    register_test_mod: Any,
    monkeypatch: pytest.MonkeyPatch,
    omitted_file: str,
    should_fail: bool,
) -> None:
    domain, mod_uid, item, _archive_path, staging_dir = _prepare_mod(
        isolated_db, test_plugin, register_test_mod, omit={omitted_file}
    )
    game_root = test_plugin.deployment_root

    with ModManager(db=isolated_db) as manager:
        manager.stage_mod(domain, mod_uid, item.title, item.active_file_name)
        ctrl, window = _setup_controller(monkeypatch, manager, domain)
        try:
            ctrl._process_fomod_queue(domain, [item], [])
            _drive_dialog(window, {0: ["One"]})

            if should_fail:
                from dunamodmanager.core.fomod import apply_fomod_installation

                fomod_cfg = parse_fomod(staging_dir)
                assert fomod_cfg is not None
                installs = (
                    fomod_cfg.required_files
                    if omitted_file == "base.dat"
                    else fomod_cfg.steps[0].groups[0].plugins[0].files
                )
                with pytest.raises(MissingFOMODSourceError) as exc_info:
                    apply_fomod_installation(staging_dir, installs)
                assert omitted_file in exc_info.value.missing_sources
                assert isolated_db.get_local_file_status(domain, item.active_file_name) != (
                    ModStatus.ENABLED
                )
                assert _snapshot_tree(game_root) == {}
                assert any(omitted_file in toast for toast in ctrl.toasts)
            else:
                assert isolated_db.get_local_file_status(domain, item.active_file_name) == (
                    ModStatus.ENABLED
                )
                assert set(_snapshot_tree(game_root)) == {
                    "mods/base.dat",
                    "mods/a.dat",
                    "mods/x.dat",
                }
        finally:
            window.destroy()


def test_version_gated_conditional_files_evaluate_constraints_explicitly(
    isolated_db: DatabaseManager,
    test_plugin: Any,
    register_test_mod: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    xml = _standard_module_xml(version_gate="999.0")
    domain, mod_uid, item, _archive_path, staging_dir = _prepare_mod(
        isolated_db, test_plugin, register_test_mod, xml=xml
    )

    with ModManager(db=isolated_db) as manager:
        manager.stage_mod(domain, mod_uid, item.title, item.active_file_name)
        config_obj = parse_fomod(staging_dir)
        assert config_obj is not None
        dep_elem = config_obj.conditional_patterns[3].dependencies

        unresolved: list[str] = []
        assert (
            evaluate_dependencies(dep_elem, {}, None, unresolved_game_versions=unresolved) is False
        )
        assert unresolved == ["999.0"]
        assert evaluate_dependencies(dep_elem, {}, "1.0") is False
        assert evaluate_dependencies(dep_elem, {}, "999.0") is True
        assert evaluate_dependencies(dep_elem, {}, "1000.0") is True

        lower_eval = evaluate_fomod_configuration(
            config_obj, legacy_selections={"Pick": ["One"]}, game_version="1.0"
        )
        assert "mods/v.dat" not in {i.destination for i in lower_eval.installs}

        match_eval = evaluate_fomod_configuration(
            config_obj, legacy_selections={"Pick": ["One"]}, game_version="999.0"
        )
        assert "mods/v.dat" in {i.destination for i in match_eval.installs}

        unknown_eval = evaluate_fomod_configuration(
            config_obj, legacy_selections={"Pick": ["One"]}, game_version=None
        )
        assert "mods/v.dat" not in {i.destination for i in unknown_eval.installs}
        assert unknown_eval.unresolved_game_versions == ["999.0"]

        # Install through controller without known game version must exclude v.dat.
        ctrl, window = _setup_controller(monkeypatch, manager, domain)
        try:
            ctrl._process_fomod_queue(domain, [item], [])
            _drive_dialog(window, {0: ["One"]})
            assert not (staging_dir / "mods" / "v.dat").exists()

            # Drift evaluation surfaces unresolved version requirements.
            recipe = manager.resolve_staging_recipe(
                domain, mod_uid, title=item.title, file_name=item.active_file_name
            )
            assert recipe is not None
            drift = StagingRecipeService(isolated_db, manager).evaluate_update_drift(
                recipe, [], config_obj
            )
            assert any("999.0" in note for note in drift.notes)
        finally:
            window.destroy()


def test_refresh_removes_obsolete_unmodified_fomod_files_and_keeps_edits(
    isolated_db: DatabaseManager,
    test_plugin: Any,
    register_test_mod: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    domain, mod_uid, item, archive_path, staging_dir = _prepare_mod(
        isolated_db, test_plugin, register_test_mod
    )
    game_root = test_plugin.deployment_root

    with ModManager(db=isolated_db) as manager:
        manager.stage_mod(domain, mod_uid, item.title, item.active_file_name)
        ctrl, window = _setup_controller(monkeypatch, manager, domain)
        try:
            ctrl._process_fomod_queue(domain, [item], [])
            _drive_dialog(window, {0: ["One"]})
            assert (staging_dir / FOMOD_OUTPUTS_MANIFEST).is_file()

            # Add custom file and disable.
            (staging_dir / "mods" / "user.ini").write_bytes(b"custom")
            manager.disable_mod(domain, mod_uid, item.title, item.active_file_name)
            original = manager.resolve_staging_recipe(
                domain, mod_uid, title=item.title, file_name=item.active_file_name
            )
            assert original is not None

            # Exclude unmodified conditional x.dat -> x.dat disappears, user.ini survives.
            excl_recipe = StagingRecipe(
                game_id=domain,
                mod_uid=mod_uid,
                variant_key=original.variant_key,
                profile_id=original.profile_id,
                recipe_type=RecipeType.HYBRID,
                fomod_selections=dict(original.fomod_selections or {}),
                fomod_flags=dict(original.fomod_flags),
                fomod_group_selections=(
                    [dict(e) for e in original.fomod_group_selections]
                    if original.fomod_group_selections is not None
                    else None
                ),
                excluded_patterns=["mods/x.dat"],
                source_archive_name=item.active_file_name,
            )
            service = StagingRecipeService(isolated_db, manager)
            service.reextract_and_apply_recipe(
                staging_dir, archive_path, recipe=excl_recipe, existing_recipe=original
            )
            assert not (staging_dir / "mods" / "x.dat").exists()
            assert (staging_dir / "mods" / "user.ini").read_bytes() == b"custom"

            # Reinstall One cleanly, edit x.dat, then switch to Two -> edited x.dat survives.
            manager.apply_and_save_recipe(
                original,
                staging_dir,
                archive_path,
                title=item.title,
                file_name=item.active_file_name,
                deploy=True,
            )
            (staging_dir / "mods" / "x.dat").write_bytes(b"user-edited-x")
            two_recipe = StagingRecipe(
                game_id=domain,
                mod_uid=mod_uid,
                variant_key=original.variant_key,
                profile_id=original.profile_id,
                recipe_type=RecipeType.FOMOD,
                fomod_selections={"Pick": ["Two"]},
                fomod_flags={"choice": "b"},
                source_archive_name=item.active_file_name,
            )
            manager.apply_and_save_recipe(
                two_recipe,
                staging_dir,
                archive_path,
                title=item.title,
                file_name=item.active_file_name,
                deploy=True,
            )
            assert set(_payload_files(staging_dir)) == {
                "mods/base.dat",
                "mods/b.dat",
                "mods/y.dat",
                "mods/x.dat",
                "mods/user.ini",
            }
            assert (staging_dir / "mods" / "x.dat").read_bytes() == b"user-edited-x"
            assert not (game_root / "mods" / "a.dat").exists()
            assert (game_root / "mods" / "b.dat").read_bytes() == b"B"
        finally:
            window.destroy()


def test_apply_and_save_recipe_leaves_no_orphaned_temp_trees_across_failures(
    isolated_db: DatabaseManager,
    test_plugin: Any,
    register_test_mod: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    domain, mod_uid, item, archive_path, staging_dir = _prepare_mod(
        isolated_db, test_plugin, register_test_mod
    )
    with ModManager(db=isolated_db) as manager:
        manager.stage_mod(domain, mod_uid, item.title, item.active_file_name)
        ctrl, window = _setup_controller(monkeypatch, manager, domain)
        try:
            ctrl._process_fomod_queue(domain, [item], [])
            _drive_dialog(window, {0: ["One"]})
            original = manager.resolve_staging_recipe(
                domain, mod_uid, title=item.title, file_name=item.active_file_name
            )
            assert original is not None

            # Disabled unchanged save completes cleanly with no leftover private trees.
            manager.disable_mod(domain, mod_uid, item.title, item.active_file_name)
            manager.apply_and_save_recipe(
                original,
                staging_dir,
                archive_path,
                title=item.title,
                file_name=item.active_file_name,
                deploy=False,
            )
            assert {p.name for p in staging_dir.parent.iterdir()} == {staging_dir.name}

            # Enabled change to Two succeeds cleanly.
            manager.enable_mod(domain, mod_uid, item.title, item.active_file_name)
            two_recipe = StagingRecipe(
                game_id=domain,
                mod_uid=mod_uid,
                variant_key=original.variant_key,
                profile_id=original.profile_id,
                recipe_type=RecipeType.FOMOD,
                fomod_selections={"Pick": ["Two"]},
                fomod_flags={"choice": "b"},
                source_archive_name=item.active_file_name,
            )
            manager.apply_and_save_recipe(
                two_recipe,
                staging_dir,
                archive_path,
                title=item.title,
                file_name=item.active_file_name,
                deploy=False,
            )
            assert set(_payload_files(staging_dir)) == {
                "mods/base.dat",
                "mods/b.dat",
                "mods/y.dat",
            }
            assert {p.name for p in staging_dir.parent.iterdir()} == {staging_dir.name}

            # Inject ENOSPC at save_staging_recipe twice during rerun -> zero accumulated siblings.
            real_save = manager.save_staging_recipe

            def fail_enospc(_recipe):
                raise OSError(errno.ENOSPC, "Disk full")

            monkeypatch.setattr(manager, "save_staging_recipe", fail_enospc)
            for _ in range(2):
                ctrl.rerun_fomod_installer(domain, item)
                _drive_dialog(window, {0: ["One"]})
                assert {p.name for p in staging_dir.parent.iterdir()} == {staging_dir.name}
                assert set(_payload_files(staging_dir)) == {
                    "mods/base.dat",
                    "mods/b.dat",
                    "mods/y.dat",
                }

            # Inject EIO immediately after real save_staging_recipe -> rolls back both.
            def save_then_eio(recipe):
                real_save(recipe)
                raise OSError(errno.EIO, "Input/output error")

            monkeypatch.setattr(manager, "save_staging_recipe", save_then_eio)
            ctrl.rerun_fomod_installer(domain, item)
            _drive_dialog(window, {0: ["One"]})
            assert {p.name for p in staging_dir.parent.iterdir()} == {staging_dir.name}
            assert set(_payload_files(staging_dir)) == {
                "mods/base.dat",
                "mods/b.dat",
                "mods/y.dat",
            }
            reloaded = manager.resolve_staging_recipe(
                domain, mod_uid, title=item.title, file_name=item.active_file_name
            )
            assert reloaded is not None
            assert reloaded.fomod_selections == {"Pick": ["Two"]}
        finally:
            window.destroy()


def test_fomod_metadata_cache_excluded_from_game_directory_and_manifest(
    isolated_db: DatabaseManager,
    test_plugin: Any,
    register_test_mod: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    domain, mod_uid, item, _archive_path, staging_dir = _prepare_mod(
        isolated_db, test_plugin, register_test_mod, strategy="copy"
    )
    game_root = test_plugin.deployment_root

    with ModManager(db=isolated_db) as manager:
        manager.stage_mod(domain, mod_uid, item.title, item.active_file_name)
        ctrl, window = _setup_controller(monkeypatch, manager, domain)
        try:
            ctrl._process_fomod_queue(domain, [item], [])
            _drive_dialog(window, {0: ["One"]})

            # Cache remains present and usable inside staging.
            assert (staging_dir / ".dmm_fomod" / "ModuleConfig.xml").is_file()
            assert parse_fomod(staging_dir) is not None

            # Cache is absent from both the game directory and deployment manifest.
            assert not (game_root / ".dmm_fomod").exists()
            manifest = DeploymentManifest.load(staging_dir / ".dmm_manifest.json")
            assert manifest is not None
            assert all(".dmm_fomod" not in r.rel_path for r in manifest.deployed_files)
        finally:
            window.destroy()


def test_rerun_selection_persists_across_fresh_subprocess_reopen(
    isolated_db: DatabaseManager,
    test_plugin: Any,
    register_test_mod: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    domain, mod_uid, item, _archive_path, staging_dir = _prepare_mod(
        isolated_db, test_plugin, register_test_mod, strategy="copy"
    )
    with ModManager(db=isolated_db) as manager:
        manager.stage_mod(domain, mod_uid, item.title, item.active_file_name)
        ctrl, window = _setup_controller(monkeypatch, manager, domain)
        try:
            ctrl._process_fomod_queue(domain, [item], [])
            _drive_dialog(window, {0: ["One"]})
            ctrl.rerun_fomod_installer(domain, item)
            _drive_dialog(window, {0: ["Two"]})
        finally:
            window.destroy()

    db_path = str(isolated_db.db_path)
    check_script = (
        "import json, sys\n"
        "from pathlib import Path\n"
        "from dunamodmanager.core.db.manager import DatabaseManager\n"
        "db = DatabaseManager(Path(sys.argv[1]))\n"
        "recipe = db.resolve_staging_recipe(\n"
        "    sys.argv[2], sys.argv[3], title=sys.argv[5], file_name=sys.argv[4]\n"
        ")\n"
        "status = db.get_local_file_status(sys.argv[2], sys.argv[4])\n"
        "print(json.dumps({'sel': recipe.fomod_selections if recipe else None, "
        "'flags': recipe.fomod_flags if recipe else None, 'status': str(status)}))\n"
    )
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            check_script,
            db_path,
            domain,
            mod_uid,
            item.active_file_name,
            item.title,
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    info = json.loads(proc.stdout.strip().splitlines()[-1])
    assert info["sel"] == {"Pick": ["Two"]}
    assert info["flags"] == {"choice": "b"}
    assert info["status"] == str(ModStatus.ENABLED)
    assert set(_payload_files(staging_dir)) == {"mods/base.dat", "mods/b.dat", "mods/y.dat"}
