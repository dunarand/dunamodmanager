"""Headless GUI tests for Archive Transforms UI, dialogs, and RecipeEditorDialog promotion."""

from __future__ import annotations

import weakref
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import gi
import pytest

from dunamodmanager.core.i18n import translate
from dunamodmanager.core.models.recipe import StagingRecipe
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.models import (
    ArchiveTransformCondition,
    ArchiveTransformMapping,
    ArchiveTransformRule,
    DeploymentRule,
)
from dunamodmanager.core.plugins.registry import plugin_registry
from dunamodmanager.core.services.archive_transform_service import ArchiveTransformEngine
from dunamodmanager.core.services.staging_recipe_service import (
    ArchiveTransformReevaluationSummary,
    StagedModPreviewCandidate,
)
from tests.async_helpers import find_widgets, reclaim_weakrefs, run_in_background_sync

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk  # noqa: E402

from dunamodmanager.gui import symbolic_icons as icons  # noqa: E402
from dunamodmanager.gui.game_switcher import archive_transforms_widgets as at_widgets  # noqa: E402
from dunamodmanager.gui.game_switcher import game_config_view as gc_view  # noqa: E402
from dunamodmanager.gui.game_switcher import game_config_widgets as gc_widgets  # noqa: E402
from dunamodmanager.gui.game_switcher.archive_transforms_widgets import (  # noqa: E402
    ArchiveTransformRuleDialog,
    ArchiveTransformsGroup,
    ArchiveTransformTesterDialog,
    EffectivePluginYamlDialog,
)
from dunamodmanager.gui.game_switcher.game_config_view import GameConfigView  # noqa: E402
from dunamodmanager.gui.models import ModItem  # noqa: E402
from dunamodmanager.gui.recipe_editor_dialog import RecipeEditorDialog  # noqa: E402

pytestmark = pytest.mark.gui


def _make_plugin_with_transforms(tmp_path: Path) -> BaseGamePlugin:
    dep = tmp_path / "game_root"
    dep.mkdir(parents=True, exist_ok=True)
    return BaseGamePlugin(
        game_id="Test Game",
        domain_name="test_game",
        display_name="Test Game",
        deployment_root=dep,
        deployment_rules=[
            DeploymentRule(pattern="Content/**", strategy="symlink"),
            DeploymentRule(pattern="**", strategy="ignore"),
        ],
        archive_transforms=[
            ArchiveTransformRule(
                id="rule_first",
                name="First Rule",
                when=ArchiveTransformCondition(has_any=["*.pak"], missing_all=["Content/**"]),
                route=[ArchiveTransformMapping(match="*.pak", to="Content/Paks/~mods")],
            ),
            ArchiveTransformRule(
                id="rule_second",
                name="Second Rule",
                when=ArchiveTransformCondition(has_any=["*.lua"], missing_all=["Content/**"]),
                route=[ArchiveTransformMapping(match="*.lua", to="Content/Scripts")],
            ),
        ],
    )


def _patch_sync_bg(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gc_view, "run_in_background", run_in_background_sync)
    monkeypatch.setattr(gc_widgets, "run_in_background", run_in_background_sync)
    monkeypatch.setattr(at_widgets, "run_in_background", run_in_background_sync)
    monkeypatch.setattr(
        gc_view.texture_cache,
        "load_game_cover_async",
        lambda _p, cb, *_a, **_kw: cb(None),
    )


def test_game_config_view_manages_archive_transforms_and_persists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Toggling, reordering, and resetting archive transforms update dirty state and save."""
    _patch_sync_bg(monkeypatch)
    plugin = _make_plugin_with_transforms(tmp_path)
    bundled_raw = plugin.to_dict()
    saved: list[BaseGamePlugin] = []

    monkeypatch.setattr(plugin_registry, "find_plugin", lambda _d: plugin)
    monkeypatch.setattr(
        plugin_registry,
        "save_plugin",
        lambda p, force_replace=False: (saved.append(replace(p)), tmp_path / "test_game.yaml")[1],
    )
    monkeypatch.setattr(plugin_registry.overlay_loader, "load_bundled_raw", lambda _d: bundled_raw)
    monkeypatch.setattr(plugin_registry.overlay_loader, "load_user_overlay_raw", lambda _d: None)
    monkeypatch.setattr(plugin_registry.overlay_loader, "get_overlay_error", lambda _d: None)
    monkeypatch.setattr(
        plugin_registry.overlay_loader, "get_overlay_validation_warnings", lambda _d: []
    )

    host = Gtk.Window()
    host.show_toast = MagicMock()  # type: ignore[attr-defined]
    manager = MagicMock()
    manager.staging_recipe_service = MagicMock()
    view = GameConfigView(host, manager)
    host.set_child(view)
    try:
        view.setup_game(plugin)
        assert not view.is_dirty()
        assert len(view.archive_transforms_group.working_rules) == 2

        # Test Rules button must use the dedicated flask icon role
        test_btn_content = view.archive_transforms_group.test_btn.get_child()
        assert isinstance(test_btn_content, Adw.ButtonContent)
        assert test_btn_content.get_icon_name() == icons.TEST_RULES

        # Every icon button in archive_transforms_group must have a non-empty tooltip
        icon_buttons = [
            btn
            for btn in find_widgets(view.archive_transforms_group, Gtk.Button)
            if isinstance(btn.get_child(), Gtk.Image)
            and (btn.get_child().get_icon_name() or "").startswith("dmm-")
        ]
        assert len(icon_buttons) >= 6
        for btn in icon_buttons:
            assert btn.get_tooltip_text()

        # Disable first rule via its Gtk.Switch
        switches = find_widgets(view.archive_transforms_group, Gtk.Switch)
        assert len(switches) == 2
        switches[0].set_active(False)
        assert view.is_dirty()
        assert view._working_transforms[0].enabled is False

        # Reorder first rule down
        move_down_btns = [
            btn
            for btn in find_widgets(view.archive_transforms_group, Gtk.Button)
            if isinstance(btn.get_child(), Gtk.Image)
            and btn.get_child().get_icon_name() == "dmm-move-row-down-symbolic"
        ]
        move_down_btns[0].emit("clicked")
        assert [r.id for r in view._working_transforms] == ["rule_second", "rule_first"]

        # Save and verify persisted plugin
        view._on_save()
        assert len(saved) == 1
        assert [r.id for r in saved[0].archive_transforms] == ["rule_second", "rule_first"]
        assert saved[0].archive_transforms[1].enabled is False
        assert not view.is_dirty()

        # Reset transforms back to bundled defaults
        view.archive_transforms_group.reset_btn.emit("clicked")
        assert view.is_dirty()
        assert [r.id for r in view._working_transforms] == ["rule_first", "rule_second"]
        assert view._working_transforms[0].enabled is True

        # Clicking Capabilities -> Archive Transforms jumps to deployment tab
        view.view_stack.set_visible_child_name("advanced")
        assert view.view_stack.get_visible_child_name() == "advanced"
        trans_cap_row = next(r for r in view._capability_rows if r.get_activatable())
        trans_cap_row.emit("activated")
        assert view.view_stack.get_visible_child_name() == "deployment"
    finally:
        host.destroy()


def test_game_config_view_surfaces_corrupt_overlay_and_runs_reevaluation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Corrupt overlays reveal the banner and allow reset; re-evaluation runs on confirm."""
    _patch_sync_bg(monkeypatch)
    plugin = _make_plugin_with_transforms(tmp_path)
    reset_calls: list[str] = []
    saved: list[BaseGamePlugin] = []

    monkeypatch.setattr(plugin_registry, "find_plugin", lambda _d: plugin)
    monkeypatch.setattr(
        plugin_registry,
        "save_plugin",
        lambda p, force_replace=False: (
            saved.append(replace(p)),
            reset_calls.append(p.domain_name) if force_replace else None,
            tmp_path / "test_game.yaml",
        )[2],
    )
    monkeypatch.setattr(
        plugin_registry.overlay_loader, "load_bundled_raw", lambda _d: plugin.to_dict()
    )
    monkeypatch.setattr(plugin_registry.overlay_loader, "load_user_overlay_raw", lambda _d: None)
    monkeypatch.setattr(
        plugin_registry.overlay_loader,
        "get_overlay_error",
        lambda _d: None if reset_calls else "expected a YAML mapping",
    )
    monkeypatch.setattr(
        plugin_registry.overlay_loader, "get_overlay_validation_warnings", lambda _d: []
    )
    monkeypatch.setattr(
        plugin_registry.overlay_loader,
        "reset_plugin_to_default",
        lambda d: (reset_calls.append(d), True)[1],
    )

    captured_dialogs: list[Adw.AlertDialog] = []
    monkeypatch.setattr(Adw.AlertDialog, "present", lambda dlg, *_a: captured_dialogs.append(dlg))

    host = Gtk.Window()
    host.show_toast = MagicMock()  # type: ignore[attr-defined]
    manager = MagicMock()
    manager.staging_recipe_service = MagicMock()
    manager.staging_recipe_service.reevaluate_auto_transformed_mods.return_value = (
        ArchiveTransformReevaluationSummary(evaluated=3, updated=2, unchanged=1)
    )

    view = GameConfigView(host, manager)
    host.set_child(view)
    try:
        view.setup_game(plugin)
        assert view.banner.get_revealed() is True
        assert "expected a YAML mapping" in view.banner.get_title()
        # Reset to Defaults MUST be enabled when overlay is corrupt so user can recover
        assert view._act_reset_defaults.get_enabled() is True

        # Executing Reset Defaults atomically replaces the corrupt overlay without deleting first
        view._execute_reset_defaults()
        assert reset_calls == ["test_game"]
        assert len(saved) == 1

        # Re-evaluate prompts when clean and executes service on confirm
        view.archive_transforms_group.reeval_btn.emit("clicked")
        assert len(captured_dialogs) == 1
        captured_dialogs[0].emit("response", "reeval")
        manager.staging_recipe_service.reevaluate_auto_transformed_mods.assert_called_once_with(
            "test_game"
        )
        assert host.show_toast.called

        # Dirty draft blocks re-evaluation with toast
        view._working_transforms[0].enabled = False
        view._on_field_changed()
        view.archive_transforms_group.reeval_btn.emit("clicked")
        assert len(captured_dialogs) == 1
    finally:
        host.destroy()


def test_rule_dialog_templates_live_validation_inline_route_and_duplicate(tmp_path: Path) -> None:
    """ArchiveTransformRuleDialog validates paths, commits inline routes, and guards duplicate."""
    plugin = _make_plugin_with_transforms(tmp_path)
    saved_rules: list[ArchiveTransformRule] = []
    duplicated_rules: list[ArchiveTransformRule] = []
    parent = Gtk.Window()

    # 1. Create new rule via template, verify unsafe path blocks Save, and commit inline route
    add_dlg = ArchiveTransformRuleDialog(
        parent=parent,
        plugin=plugin,
        rule=None,
        existing_ids={"rule_first"},
        is_bundled_rule=False,
        on_saved=saved_rules.append,
    )
    try:
        assert not add_dlg.save_btn.get_sensitive()
        assert list(add_dlg.template_buttons.keys()) == [
            "blank",
            "route_extension",
            "remap_subfolder",
            "wrap_loose_files",
        ]
        assert add_dlg.template_buttons["blank"].get_active() is True
        for tpl_id, tpl_row in add_dlg.template_rows.items():
            assert tpl_row.get_title()
            assert tpl_row.get_subtitle()
            assert tpl_row.get_activatable_widget() is add_dlg.template_buttons[tpl_id]
        add_dlg.template_buttons["route_extension"].set_active(True)
        assert add_dlg.template_buttons["blank"].get_active() is False
        assert add_dlg.save_btn.get_sensitive()

        # Inject traversal destination -> Save must disable and banner reveal
        add_dlg._working_routes[0]["to"] = "../escape"
        add_dlg._validate_live()
        assert not add_dlg.save_btn.get_sensitive()
        assert add_dlg.banner.get_revealed() is True

        # Fix destination and type a pending inline route without clicking '+'
        add_dlg._working_routes[0]["to"] = "Content/Paks/Custom"
        assert add_dlg._new_route_match is not None and add_dlg._new_route_to is not None
        add_dlg._new_route_match.set_text("*.utoc")
        add_dlg._new_route_to.set_text("Content/Paks/Custom")
        add_dlg._validate_live()
        assert add_dlg.save_btn.get_sensitive()
        add_dlg.save_btn.emit("clicked")
        assert len(saved_rules) == 1
        assert [r.match for r in saved_rules[0].route] == ["*.pak", "*.utoc"]
    finally:
        add_dlg.destroy()

    # 2. Edit bundled rule -> invalid edits disable Duplicate too; valid duplicate creates unique ID
    edit_dlg = ArchiveTransformRuleDialog(
        parent=parent,
        plugin=plugin,
        rule=plugin.archive_transforms[0],
        existing_ids={"rule_second"},
        is_bundled_rule=True,
        on_saved=saved_rules.append,
        on_duplicated=duplicated_rules.append,
    )
    try:
        assert isinstance(edit_dlg.id_row, Adw.ActionRow)
        assert edit_dlg.id_row.get_subtitle() == "rule_first"
        assert edit_dlg.id_row.get_subtitle_selectable() is True
        edit_dlg._working_routes[0]["to"] = "../bad"
        edit_dlg._validate_live()
        assert edit_dlg._dup_btn is not None and not edit_dlg._dup_btn.get_sensitive()
        edit_dlg._on_duplicate_clicked()
        assert duplicated_rules == []

        edit_dlg._working_routes[0]["to"] = "Content/Paks/~mods"
        edit_dlg._validate_live()
        assert edit_dlg._dup_btn.get_sensitive()
        edit_dlg._on_duplicate_clicked()
        assert len(duplicated_rules) == 1
        assert duplicated_rules[0].id != "rule_first"
    finally:
        edit_dlg.destroy()
        parent.destroy()


def test_tester_dialog_and_effective_yaml_dialog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Dry-run tester previews pristine archives for transformed mods; YAML viewer shows errors."""
    import zipfile

    from dunamodmanager.core.services.staging_recipe_service import StagedModPreviewCandidate

    _patch_sync_bg(monkeypatch)
    plugin = _make_plugin_with_transforms(tmp_path)

    # Already-transformed staging dir + pristine archive containing bare hero.pak
    sample_dir = tmp_path / "sample_staged"
    (sample_dir / "Content" / "Paks" / "~mods").mkdir(parents=True)
    (sample_dir / "Content" / "Paks" / "~mods" / "hero.pak").write_bytes(b"pak")
    archive_path = tmp_path / "hero.zip"
    with zipfile.ZipFile(archive_path, "w") as zf:
        zf.writestr("hero.pak", "pak data")

    cand = StagedModPreviewCandidate(
        mod_uid="mod-1",
        title="Hero Mod",
        file_name="hero.zip",
        staging_dir=sample_dir,
        archive_path=archive_path,
        current_auto_transform_id="rule_first",
    )

    manager = MagicMock()
    manager.staging_recipe_service = MagicMock()
    manager.staging_recipe_service.list_staged_mods_for_transform_preview.return_value = [cand]
    manager.archive_transform_service = ArchiveTransformEngine()

    parent = Gtk.Window()
    tester = ArchiveTransformTesterDialog(
        parent=parent,
        manager=manager,
        plugin=plugin,
        draft_rules=plugin.archive_transforms,
    )
    try:
        # Initial folder subtitle must sync on candidate load
        assert tester.folder_row.get_subtitle() == str(sample_dir)
        tester.run_dry_test()
        assert len(tester._result_rows) == 1
        assert len(tester._mapping_rows) == 1
        mapping_row = tester._mapping_rows[0]
        assert isinstance(mapping_row, Adw.ActionRow)
        assert mapping_row.get_title() == "hero.pak"
        assert "Content/Paks/~mods" in (mapping_row.get_subtitle() or "")
    finally:
        tester.destroy()

    # Corrupt overlay surfaces parse error instead of "No local overrides saved"
    monkeypatch.setattr(plugin_registry.overlay_loader, "load_user_overlay_raw", lambda _d: None)
    monkeypatch.setattr(
        plugin_registry.overlay_loader,
        "get_overlay_error",
        lambda _d: "malformed yaml",
    )
    yaml_dlg = EffectivePluginYamlDialog(parent=parent, plugin=plugin)
    try:
        eff_text = yaml_dlg.effective_buffer.get_text(
            yaml_dlg.effective_buffer.get_start_iter(),
            yaml_dlg.effective_buffer.get_end_iter(),
            False,
        )
        ovr_text = yaml_dlg.override_buffer.get_text(
            yaml_dlg.override_buffer.get_start_iter(),
            yaml_dlg.override_buffer.get_end_iter(),
            False,
        )
        assert "rule_first" in eff_text
        assert "malformed yaml" in ovr_text
        assert "\\n" not in ovr_text
        assert "\n# malformed yaml" in ovr_text
    finally:
        yaml_dlg.destroy()
        parent.destroy()


def test_recipe_editor_dialog_promotes_mappings_to_game_transform_rule(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """RecipeEditorDialog enables Save as Game Rule on mappings and persists via save_plugin."""
    import dunamodmanager.gui.recipe_editor_dialog as re_mod

    monkeypatch.setattr(re_mod, "run_in_background", run_in_background_sync)
    plugin = _make_plugin_with_transforms(tmp_path)
    staging_dir = tmp_path / "staging" / "mod_1"
    staging_dir.mkdir(parents=True)
    (staging_dir / "custom.pak").write_bytes(b"pak")

    saved_plugins: list[BaseGamePlugin] = []
    monkeypatch.setattr(re_mod, "get_mod_staging_dir", lambda *_a, **_kw: staging_dir)
    monkeypatch.setattr(plugin_registry, "find_plugin", lambda _g: plugin)
    monkeypatch.setattr(
        plugin_registry,
        "save_plugin",
        lambda p: (saved_plugins.append(replace(p)), tmp_path / "test_game.yaml")[1],
    )

    opened_dialogs: list[ArchiveTransformRuleDialog] = []
    orig_present = ArchiveTransformRuleDialog.present

    def _capture_present(self_dlg: ArchiveTransformRuleDialog, *args: Any, **kwargs: Any) -> None:
        opened_dialogs.append(self_dlg)

    monkeypatch.setattr(ArchiveTransformRuleDialog, "present", _capture_present)

    manager = MagicMock()
    manager.resolve_staging_recipe.return_value = None
    manager.get_standard_roots.return_value = ["Content"]
    manager.detect_variant_folders.return_value = []
    manager.get_active_profile.return_value = {"profile_id": "default", "name": "Default"}
    manager.config.get_game_download_dir.return_value = tmp_path / "downloads"

    parent = Gtk.Window()
    parent.show_toast = MagicMock()  # type: ignore[attr-defined]
    mod_item = ModItem(
        mod_uid="mod-1",
        title="Custom Pak Mod",
        active_file_name="custom_pak.zip",
    )
    dlg = RecipeEditorDialog(parent, manager, "test_game", mod_item)
    try:
        # Initially no mappings -> Save as Game Rule disabled
        assert dlg._btn_save_as_transform.get_sensitive() is False

        # Add a mapping and refresh preview -> Save as Game Rule becomes sensitive
        dlg._folder_mappings["custom.pak"] = "Content/Paks/~mods"
        dlg._update_preview()
        assert dlg._btn_save_as_transform.get_sensitive() is True

        dlg._btn_save_as_transform.emit("clicked")
        assert len(opened_dialogs) == 1
        rule_dlg = opened_dialogs[0]
        try:
            assert rule_dlg.save_btn.get_sensitive() is True
            rule_dlg.save_btn.emit("clicked")
        finally:
            rule_dlg.destroy()

        assert len(saved_plugins) == 1
        assert saved_plugins[0].archive_transforms[0].route[0].match == "*.pak"
        assert saved_plugins[0].archive_transforms[0].route[0].to == "Content/Paks/~mods"
        assert parent.show_toast.called
    finally:
        monkeypatch.setattr(ArchiveTransformRuleDialog, "present", orig_present)
        dlg.destroy()
        parent.destroy()


def test_archive_transform_widgets_dispose_is_idempotent_and_reclaims_weakrefs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """All four archive transform widgets/dialogs release weakrefs cleanly on teardown."""
    _patch_sync_bg(monkeypatch)
    plugin = _make_plugin_with_transforms(tmp_path)
    monkeypatch.setattr(plugin_registry.overlay_loader, "load_user_overlay_raw", lambda _d: None)
    monkeypatch.setattr(plugin_registry.overlay_loader, "get_overlay_error", lambda _d: None)

    sample_dir = tmp_path / "sample_mod"
    sample_dir.mkdir(parents=True, exist_ok=True)
    (sample_dir / "mod.pak").write_bytes(b"pak")

    cand = StagedModPreviewCandidate(
        mod_uid="mod-1",
        title="Sample Mod",
        file_name="sample.zip",
        staging_dir=sample_dir,
        archive_path=None,
        current_auto_transform_id=None,
    )
    manager = MagicMock()
    manager.staging_recipe_service = MagicMock()
    manager.staging_recipe_service.list_staged_mods_for_transform_preview.return_value = [cand]
    manager.archive_transform_service = ArchiveTransformEngine()

    def _release_from_window_tracker(*windows: Gtk.Window) -> None:
        closure = getattr(Gtk.Window.__init__, "__closure__", None) or ()
        for cell in closure:
            val = cell.cell_contents
            if isinstance(val, list):
                for win in windows:
                    while win in val:
                        val.remove(win)

    def _build_and_teardown_group() -> weakref.ReferenceType[ArchiveTransformsGroup]:
        parent = Gtk.Window()
        group = ArchiveTransformsGroup(
            get_plugin=lambda: plugin,
            get_parent_window=lambda: parent,
            on_changed=lambda: None,
            on_test_rules=lambda: None,
            on_reevaluate_mods=lambda: None,
        )
        parent.set_child(group)
        custom_rule = ArchiveTransformRule(
            id="rule_custom",
            name="Custom Rule",
            when=ArchiveTransformCondition(has_any=["*.txt"]),
            route=[ArchiveTransformMapping(match="*.txt", to="Docs")],
        )
        group.set_rules(
            [deepcopy_rule for deepcopy_rule in plugin.archive_transforms] + [custom_rule],
            plugin.archive_transforms,
            is_bundled_game=True,
        )
        ref = weakref.ref(group)
        parent.destroy()
        group.dispose()
        assert group._disposed is True
        group.dispose()
        _release_from_window_tracker(parent)
        return ref

    def _build_and_teardown_rule_dialog() -> weakref.ReferenceType[ArchiveTransformRuleDialog]:
        parent = Gtk.Window()
        dlg = ArchiveTransformRuleDialog(
            parent=parent,
            plugin=plugin,
            rule=plugin.archive_transforms[0],
            existing_ids={"rule_second"},
            is_bundled_rule=True,
            on_saved=lambda _r: None,
            on_duplicated=lambda _r: None,
        )
        dlg._working_routes.append({"match": "*.lua", "to": "Content/Scripts", "exclude": []})
        dlg._rebuild_routes()
        ref = weakref.ref(dlg)
        dlg.destroy()
        dlg.dispose()
        assert dlg._disposed is True
        dlg.dispose()
        parent.destroy()
        _release_from_window_tracker(dlg, parent)
        return ref

    def _build_and_teardown_new_rule_dialog() -> weakref.ReferenceType[ArchiveTransformRuleDialog]:
        parent = Gtk.Window()
        dlg = ArchiveTransformRuleDialog(
            parent=parent,
            plugin=plugin,
            rule=None,
            existing_ids={"rule_first"},
            is_bundled_rule=False,
            on_saved=lambda _r: None,
        )
        dlg.template_buttons["remap_subfolder"].set_active(True)
        ref = weakref.ref(dlg)
        dlg.destroy()
        dlg.dispose()
        assert dlg._disposed is True
        dlg.dispose()
        parent.destroy()
        _release_from_window_tracker(dlg, parent)
        return ref

    def _build_and_teardown_tester_dialog() -> weakref.ReferenceType[ArchiveTransformTesterDialog]:
        parent = Gtk.Window()
        dlg = ArchiveTransformTesterDialog(
            parent=parent,
            manager=manager,
            plugin=plugin,
            draft_rules=plugin.archive_transforms,
        )
        dlg.run_dry_test()
        ref = weakref.ref(dlg)
        dlg.destroy()
        dlg.dispose()
        assert dlg._disposed is True
        dlg.dispose()
        parent.destroy()
        _release_from_window_tracker(dlg, parent)
        return ref

    def _build_and_teardown_yaml_dialog() -> weakref.ReferenceType[EffectivePluginYamlDialog]:
        parent = Gtk.Window()
        dlg = EffectivePluginYamlDialog(parent=parent, plugin=plugin)
        ref = weakref.ref(dlg)
        dlg.emit("close-request")
        assert dlg._disposed is True
        dlg.dispose()
        dlg.destroy()
        parent.destroy()
        _release_from_window_tracker(dlg, parent)
        return ref

    refs = (
        _build_and_teardown_group(),
        _build_and_teardown_rule_dialog(),
        _build_and_teardown_new_rule_dialog(),
        _build_and_teardown_tester_dialog(),
        _build_and_teardown_yaml_dialog(),
    )
    reclaim_weakrefs(*refs)
    assert all(r() is None for r in refs)


def test_tester_dialog_preserves_custom_folder_renders_errors_and_respects_opt_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Tester preserves custom folder across async load, renders errors, and respects opt-out."""
    plugin = _make_plugin_with_transforms(tmp_path)
    pending_jobs: list[tuple[Any, Any, Any]] = []

    def _capture_bg(
        task: Any, on_success: Any = None, on_error: Any = None, *_a: Any, **_kw: Any
    ) -> None:
        pending_jobs.append((task, on_success, on_error))

    monkeypatch.setattr(at_widgets, "run_in_background", _capture_bg)

    sample_dir = tmp_path / "staged_mod"
    (sample_dir / "Content" / "Paks" / "~mods").mkdir(parents=True)
    (sample_dir / "Content" / "Paks" / "~mods" / "raw.pak").write_bytes(b"pak")
    custom_dir = tmp_path / "custom_folder"
    custom_dir.mkdir()
    archive_path = tmp_path / "ignored_opt_out.zip"
    archive_path.write_bytes(b"not-a-zip")

    opted_out_cand = StagedModPreviewCandidate(
        mod_uid="mod-opt-out",
        title="Opted Out Mod",
        file_name="optout.zip",
        staging_dir=sample_dir,
        archive_path=archive_path,
        current_auto_transform_id=StagingRecipe.AUTO_TRANSFORM_DISABLED,
    )

    preview_calls: list[dict[str, Any]] = []
    fake_engine = MagicMock()

    def _preview(*args: Any, **kwargs: Any) -> Any:
        preview_calls.append({"args": args, "kwargs": kwargs})
        return ArchiveTransformEngine().preview_transforms(*args, **kwargs)

    fake_engine.preview_transforms.side_effect = _preview

    manager = MagicMock()
    manager.staging_recipe_service = MagicMock()
    manager.staging_recipe_service.list_staged_mods_for_transform_preview.return_value = [
        opted_out_cand
    ]
    manager.archive_transform_service = fake_engine

    parent = Gtk.Window()
    tester = ArchiveTransformTesterDialog(
        parent=parent,
        manager=manager,
        plugin=plugin,
        draft_rules=plugin.archive_transforms,
    )
    try:
        # 1. Select custom folder BEFORE candidate loading completes
        assert len(pending_jobs) == 1
        tester._custom_folder = custom_dir
        tester.folder_row.set_subtitle(str(custom_dir))
        tester.run_btn.set_sensitive(True)

        # Complete candidate load -> custom folder and subtitle must be preserved
        load_task, load_done, load_err = pending_jobs.pop(0)
        run_in_background_sync(load_task, load_done, load_err)
        assert tester._custom_folder == custom_dir
        assert tester.folder_row.get_subtitle() == str(custom_dir)
        selected = tester._selected_target()
        assert selected is not None and selected[0] == custom_dir and selected[1] is None

        # 2. Switch to opted-out candidate -> archive_path=None, no main-thread is_file()
        tester.mod_combo.set_selected(0)
        tester._on_mod_selected(tester.mod_combo, None)
        assert tester._custom_folder is None
        monkeypatch.setattr(
            Path,
            "is_file",
            lambda _self: (_ for _ in ()).throw(AssertionError("main-thread is_file() called")),
        )
        target = tester._selected_target()
        assert target is not None
        assert target[0] == sample_dir
        assert target[1] is None
        monkeypatch.undo()
        monkeypatch.setattr(at_widgets, "run_in_background", _capture_bg)

        tester.run_dry_test()
        assert len(pending_jobs) == 1
        test_task, test_done, test_err = pending_jobs.pop(0)
        run_in_background_sync(test_task, test_done, test_err)
        assert len(preview_calls) == 1
        assert preview_calls[0]["kwargs"]["archive_path"] is None

        # 3. Preview failure clears prior results and renders warning error row + empty mappings
        fake_engine.preview_transforms.side_effect = RuntimeError("corrupt archive stream")
        tester.run_dry_test()
        assert len(pending_jobs) == 1
        err_task, err_done, err_cb = pending_jobs.pop(0)
        run_in_background_sync(err_task, err_done, err_cb)

        assert tester.run_btn.get_sensitive() is True
        assert len(tester._result_rows) == 1
        err_row = tester._result_rows[0]
        assert isinstance(err_row, Adw.ActionRow)
        assert err_row.get_title() == translate(
            "ui.game_config.transforms.tester.result_error_title"
        )
        assert "corrupt archive stream" in (err_row.get_subtitle() or "")
        assert len(tester._mapping_rows) == 1
        assert tester._mapping_rows[0].get_title() == translate(
            "ui.game_config.transforms.tester.mappings_empty_title"
        )
    finally:
        tester.destroy()
        parent.destroy()


def test_game_config_view_game_switch_during_reevaluation_and_dispose_cancels_idle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Switching games restores re-eval button & ignores stale jobs; dispose cancels idle."""
    plugin_a = _make_plugin_with_transforms(tmp_path)
    plugin_b = replace(
        plugin_a, game_id="other_game", domain_name="other_game", display_name="Other"
    )
    pending_reeval_jobs: list[tuple[Any, Any, Any]] = []

    def _capture_bg(
        task: Any, on_success: Any = None, on_error: Any = None, *_a: Any, **_kw: Any
    ) -> None:
        if task.__name__ == "_task" and task.__qualname__.startswith(
            "GameConfigView._on_reevaluate_mods"
        ):
            pending_reeval_jobs.append((task, on_success, on_error))
            return
        run_in_background_sync(task, on_success, on_error)

    monkeypatch.setattr(gc_view, "run_in_background", _capture_bg)
    monkeypatch.setattr(gc_widgets, "run_in_background", run_in_background_sync)
    monkeypatch.setattr(at_widgets, "run_in_background", run_in_background_sync)
    monkeypatch.setattr(
        gc_view.texture_cache,
        "load_game_cover_async",
        lambda _p, cb, *_a, **_kw: cb(None),
    )
    monkeypatch.setattr(plugin_registry.overlay_loader, "load_bundled_raw", lambda _d: None)
    monkeypatch.setattr(plugin_registry.overlay_loader, "load_user_overlay_raw", lambda _d: None)
    monkeypatch.setattr(plugin_registry.overlay_loader, "get_overlay_error", lambda _d: None)
    monkeypatch.setattr(
        plugin_registry.overlay_loader, "get_overlay_validation_warnings", lambda _d: []
    )

    captured_dialogs: list[Adw.AlertDialog] = []
    monkeypatch.setattr(Adw.AlertDialog, "present", lambda dlg, *_a: captured_dialogs.append(dlg))

    toasts: list[str] = []
    host = Gtk.Window()
    host.show_toast = lambda msg: toasts.append(msg)  # type: ignore[attr-defined]
    manager = MagicMock()
    manager.staging_recipe_service = MagicMock()
    manager.staging_recipe_service.reevaluate_auto_transformed_mods.return_value = (
        ArchiveTransformReevaluationSummary(evaluated=2, updated=1, unchanged=1)
    )

    view = GameConfigView(host, manager)
    host.set_child(view)
    try:
        view.setup_game(plugin_a)
        view.archive_transforms_group.reeval_btn.emit("clicked")
        assert len(captured_dialogs) == 1
        captured_dialogs[0].emit("response", "reeval")

        assert view._reevaluating is True
        assert view.archive_transforms_group.reeval_btn.get_sensitive() is False
        assert view.request_close() is False
        view._on_save()
        view._confirm_reset_defaults()
        view._execute_reset_defaults()
        assert view._saving is False
        assert len(pending_reeval_jobs) == 1

        # Switch to plugin_b while plugin_a re-evaluation is still in flight
        view.setup_game(plugin_b)
        assert view._reevaluating is False
        assert view.archive_transforms_group.reeval_btn.get_sensitive() is True

        # Start re-evaluation for plugin_b
        view.archive_transforms_group.reeval_btn.emit("clicked")
        assert len(captured_dialogs) == 2
        captured_dialogs[1].emit("response", "reeval")
        assert view._reevaluating is True
        assert view.archive_transforms_group.reeval_btn.get_sensitive() is False
        assert len(pending_reeval_jobs) == 2

        # Finish stale plugin_a job -> must NOT clobber plugin_b's _reevaluating or emit a toast
        stale_task, stale_done, stale_err = pending_reeval_jobs[0]
        run_in_background_sync(stale_task, stale_done, stale_err)
        assert view._reevaluating is True
        assert view.archive_transforms_group.reeval_btn.get_sensitive() is False
        assert toasts == []

        # Finish current plugin_b job -> restores button and emits toast
        cur_task, cur_done, cur_err = pending_reeval_jobs[1]
        run_in_background_sync(cur_task, cur_done, cur_err)
        assert view._reevaluating is False
        assert view.archive_transforms_group.reeval_btn.get_sensitive() is True
        assert len(toasts) == 1

        # Toggling a switch schedules an idle rebuild; dispose() must dispose group & remove source
        switches = find_widgets(view.archive_transforms_group, Gtk.Switch)
        assert switches
        switches[0].set_active(False)
        idle_id = view.archive_transforms_group._rebuild_idle_id
        assert idle_id is not None
        view.dispose()
        assert view.archive_transforms_group._disposed is True
        assert view.archive_transforms_group._rebuild_idle_id is None
        assert GLib.MainContext.default().find_source_by_id(idle_id) is None
    finally:
        host.destroy()


def test_archive_transforms_group_renders_colored_status_icons_with_tooltips(
    tmp_path: Path,
) -> None:
    """Bundled, modified, custom, and disabled rules render colored icons with tooltips."""
    plugin = _make_plugin_with_transforms(tmp_path)
    bundled_rules = list(plugin.archive_transforms)

    bundled_unmodified = replace(bundled_rules[0])
    bundled_modified = replace(
        bundled_rules[1],
        name="Second Rule (Edited)",
    )
    custom_rule = ArchiveTransformRule(
        id="rule_custom",
        name="Custom Rule",
        when=ArchiveTransformCondition(has_any=["*.ini"], missing_all=["Content/**"]),
        route=[ArchiveTransformMapping(match="*.ini", to="Content/Config")],
    )
    disabled_rule = ArchiveTransformRule(
        id="rule_disabled",
        name="Disabled Rule",
        enabled=False,
        when=ArchiveTransformCondition(has_any=["*.cfg"], missing_all=["Content/**"]),
        route=[ArchiveTransformMapping(match="*.cfg", to="Content/Config")],
    )

    parent = Gtk.Window()
    group = ArchiveTransformsGroup(
        get_plugin=lambda: plugin,
        get_parent_window=lambda: parent,
    )
    parent.set_child(group)
    try:
        group.set_rules(
            [bundled_unmodified, bundled_modified, custom_rule, disabled_rule],
            bundled_rules,
            is_bundled_game=True,
        )

        # Text status pills must no longer be used for transform rule origins
        pill_labels = [
            lbl for lbl in find_widgets(group, Gtk.Label) if lbl.has_css_class("status-pill")
        ]
        assert pill_labels == []

        expected = [
            (
                icons.TRANSFORM_BUNDLED,
                "accent",
                translate("ui.game_config.transforms.origin_bundled"),
            ),
            (
                icons.TRANSFORM_MODIFIED,
                "warning",
                translate("ui.game_config.transforms.origin_modified"),
            ),
            (
                icons.TRANSFORM_CUSTOM,
                "success",
                translate("ui.game_config.transforms.origin_custom"),
            ),
            (
                icons.DISABLED,
                "dim-label",
                translate("ui.game_config.transforms.origin_disabled"),
            ),
        ]
        rule_rows = [row for row in group.tracked_rows if isinstance(row, Adw.ActionRow)]
        assert len(rule_rows) == 4
        for row, (icon_name, color_class, expected_tip) in zip(rule_rows, expected, strict=True):
            status_icons = [
                img
                for img in find_widgets(row, Gtk.Image)
                if img.get_icon_name() == icon_name and img.get_tooltip_text() == expected_tip
            ]
            assert len(status_icons) == 1
            assert status_icons[0].has_css_class(color_class)
    finally:
        group.dispose()
        parent.destroy()
