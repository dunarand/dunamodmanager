from __future__ import annotations

from unittest.mock import MagicMock
from uuid import uuid4
from zipfile import ZipFile

import gi
import pytest

from dunamodmanager.core.models.recipe import RecipeType, StagingRecipe
from dunamodmanager.gui.controllers.mod_actions import lifecycle
from dunamodmanager.gui.fomod_dialog import FOMODInstallerDialog
from dunamodmanager.gui.models import ModItem
from dunamodmanager.gui.variant_dialog import VariantSelectorDialog
from tests.gui.controllers.helpers import DummyLifecycleController

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Gdk", "4.0")
from gi.repository import Adw, Gdk, Gtk  # noqa: E402

_present_window = Gtk.Window.present


def dispatch(task, on_success=None, on_error=None, **_kwargs):
    try:
        result = task()
    except Exception as error:
        if on_error is None:
            raise
        on_error(error)
    else:
        if on_success is not None:
            on_success(result)


@pytest.fixture
def controller(monkeypatch):
    Adw.init()
    # The shared GUI fixture suppresses presentation by default. GTK only
    # delivers Window.close() to a realized window.
    monkeypatch.setattr(Gtk.Window, "present", _present_window)
    window = Gtk.Window()
    window.spinner = MagicMock()
    manager = MagicMock()
    manager.get_active_profile.return_value = None
    manager.resolve_staging_recipe.return_value = None
    manager.enable_mod.return_value = []
    ctrl = DummyLifecycleController(manager, window)
    ctrl.schedule_collision_check = MagicMock()
    window._process_fomod_queue = ctrl._process_fomod_queue
    window._check_structure_and_enable = MagicMock()
    window._do_enable_items = MagicMock()
    window._refresh_item_inplace = MagicMock()
    window.present()
    monkeypatch.setattr(lifecycle, "run_in_background", dispatch)
    try:
        yield ctrl
    finally:
        for child in list(Gtk.Window.get_toplevels()):
            if child.get_transient_for() is window:
                child.destroy()
        window.destroy()


def get_dialog(controller, dialog_type):
    dialogs = [
        dialog
        for dialog in Gtk.Window.get_toplevels()
        if isinstance(dialog, dialog_type) and dialog.get_transient_for() is controller.window
    ]
    assert len(dialogs) == 1
    assert dialogs[0].get_visible()
    return dialogs[0]


def dismiss(dialog, action, cancel_button):
    if action == "cancel":
        cancel_button.emit("clicked")
    elif action == "close":
        dialog.close()
    else:
        key = next(
            item
            for item in dialog.observe_controllers()
            if isinstance(item, Gtk.EventControllerKey)
        )
        assert key.emit("key-pressed", Gdk.KEY_Escape, 0, Gdk.ModifierType(0))


def make_item(name):
    return ModItem(mod_uid=str(uuid4()), title=name, active_file_name=f"{name}.zip")


def make_fomod(staging, group_type):
    (staging / "fomod").mkdir(parents=True)
    (staging / "fomod" / "ModuleConfig.xml").write_text(f"""
        <config><installSteps>
          <installStep name="Core"><group name="Files" type="{group_type}">
            <plugin name="Required payload">
              <typeDescriptor><type name="Required"/></typeDescriptor>
              <conditionFlags><flag name="installed">yes</flag></conditionFlags>
              <files><file source="core.txt" destination="archive/core.txt"/></files>
            </plugin>
          </group></installStep>
          <installStep name="Patches">
            <visible><dependencies>
              <flagDependency flag="installed" value="yes"/>
              <fileDependency file="external.bin" state="Active"/>
            </dependencies></visible>
            <group name="Extras" type="SelectAny">
              <plugin name="Extra">
                <files><file source="extra.txt" destination="archive/extra.txt"/></files>
              </plugin>
            </group>
          </installStep>
        </installSteps>
        <conditionalFileInstalls><pattern><dependencies>
          <fileDependency file="external.bin" state="Active"/>
        </dependencies><files>
          <file source="patch.txt" destination="archive/patch.txt"/>
        </files></pattern></conditionalFileInstalls></config>
    """)
    for name in ("core.txt", "extra.txt", "patch.txt"):
        (staging / name).write_text(name)


@pytest.mark.parametrize("group_type", ["SelectExactlyOne", "SelectAny"])
@pytest.mark.parametrize("saved", [False, True])
def test_fomod_queue_installs_required_options_and_advances_once(
    controller, monkeypatch, test_plugin, tmp_path, group_type, saved
):
    game = test_plugin.game_id
    (test_plugin.deployment_root / "External.BIN").touch()
    first, second, next_item = (make_item(name) for name in ("first", "second", "safe"))
    for item in (first, second):
        make_fomod(tmp_path / item.title, group_type)
    monkeypatch.setattr(
        lifecycle, "get_mod_staging_dir", lambda _game, _uid, title, **_: tmp_path / title
    )
    if saved:
        recipe = StagingRecipe(
            game_id=game,
            mod_uid=str(first.mod_uid),
            recipe_type=RecipeType.FOMOD,
            fomod_selections={"Patches": ["Extra"]},
        )
        controller.manager.resolve_staging_recipe.side_effect = [recipe, None]

    controller._process_fomod_queue(game, [first, second], [next_item])
    for item in (first, second):
        dialog = get_dialog(controller, FOMODInstallerDialog)
        assert dialog.btn_next.get_sensitive()
        dialog.btn_next.emit("clicked")
        assert dialog.btn_back.get_sensitive()
        dialog.btn_back.emit("clicked")
        assert not dialog.btn_back.get_sensitive()
        assert dialog.btn_next.get_sensitive()
        dialog.btn_next.emit("clicked")
        dialog.btn_next.emit("clicked")
        # An obsolete action cannot repeat the install or advance the next wizard.
        dialog.btn_next.emit("clicked")
        dialog.btn_cancel.emit("clicked")

        stage = tmp_path / item.title
        expected = {"core.txt", "patch.txt"}
        if saved and item is first:
            expected.add("extra.txt")
        assert {path.name for path in (stage / "archive").iterdir()} == expected
        assert all((stage / "archive" / name).read_text() == name for name in expected)

    assert controller.manager.enable_mod.call_count == 2
    first_recipe, second_recipe = [
        call.args[0] for call in controller.manager.save_staging_recipe.call_args_list
    ]
    assert first_recipe.fomod_selections == (
        {"Core": ["Required payload"], "Patches": ["Extra"]}
        if saved
        else {"Core": ["Required payload"]}
    )
    assert second_recipe.fomod_selections == {"Core": ["Required payload"]}
    assert first_recipe.fomod_flags == second_recipe.fomod_flags == {"installed": "yes"}
    controller.window._check_structure_and_enable.assert_called_once_with(
        game, [next_item], pending_no_deployable=None
    )


@pytest.mark.parametrize("action", ["cancel", "close", "escape", "apply-error"])
def test_fomod_queue_dismissal_or_failure_advances_once(
    controller, monkeypatch, test_plugin, tmp_path, action
):
    game = test_plugin.game_id
    first, second, next_item = (make_item(name) for name in ("first", "second", "safe"))
    for item in (first, second):
        make_fomod(tmp_path / item.title, "SelectExactlyOne")
    monkeypatch.setattr(
        lifecycle, "get_mod_staging_dir", lambda _game, _uid, title, **_: tmp_path / title
    )
    if action == "apply-error":
        from dunamodmanager.core.services import mod_service as mod_service_mod

        apply = mod_service_mod.apply_fomod_installation

        def fail_first(path, installs, **_kwargs):
            if path.name == first.title:
                raise PermissionError("cannot write staged files")
            return apply(path, installs, **_kwargs)

        monkeypatch.setattr(mod_service_mod, "apply_fomod_installation", fail_first)
    controller._process_fomod_queue(game, [first, second], [next_item])
    dialog = get_dialog(controller, FOMODInstallerDialog)
    if action == "apply-error":
        dialog.btn_next.emit("clicked")
    else:
        dismiss(dialog, action, dialog.btn_cancel)
    second_dialog = get_dialog(controller, FOMODInstallerDialog)
    assert second_dialog is not dialog
    dialog.btn_cancel.emit("clicked")
    dialog.btn_next.emit("clicked")
    assert get_dialog(controller, FOMODInstallerDialog) is second_dialog
    assert controller.manager.enable_mod.call_count == 0
    second_dialog.btn_next.emit("clicked")
    controller.manager.enable_mod.assert_called_once_with(
        game, second.mod_uid, second.title, second.active_file_name
    )
    controller.manager.save_staging_recipe.assert_called_once()
    controller.window._check_structure_and_enable.assert_called_once_with(
        game, [next_item], pending_no_deployable=None
    )


@pytest.mark.parametrize("action", ["cancel", "close", "escape", "apply", "missing-archive"])
def test_variant_batch_continues_once(controller, monkeypatch, test_plugin, tmp_path, action):
    game = test_plugin.game_id
    variant_item, next_item = (make_item(name) for name in ("variant", "safe"))
    if action != "missing-archive":
        (tmp_path / variant_item.active_file_name).touch()
    config = MagicMock()
    config.get_game_download_dir.return_value = tmp_path
    monkeypatch.setattr(lifecycle, "get_config", lambda: config)
    monkeypatch.setattr(
        lifecycle, "get_mod_staging_dir", lambda *_args, **_kwargs: tmp_path / "stage"
    )

    shown_alerts: list[Adw.AlertDialog] = []
    monkeypatch.setattr(
        Adw.AlertDialog,
        "present",
        lambda dlg, _parent=None: shown_alerts.append(dlg),
    )

    controller._handle_variant_archive_mods(
        game, [variant_item, next_item], [(variant_item, ["Option"])]
    )
    assert len(shown_alerts) == 1
    prompt = shown_alerts[0]
    assert prompt.get_default_response() == "cancel"
    assert prompt.get_close_response() == "cancel"
    prompt.emit("response", "select_variant")
    dialog = get_dialog(controller, VariantSelectorDialog)
    if action in ("apply", "missing-archive"):
        dialog._btn_apply.emit("clicked")
    else:
        dismiss(dialog, action, dialog._btn_cancel)
    dialog._btn_cancel.emit("clicked")
    dialog._btn_apply.emit("clicked")

    if action == "apply":
        controller.manager.apply_and_save_recipe.assert_called_once()
        controller.window._do_enable_items.assert_called_once_with(game, [variant_item, next_item])
        controller.window._check_structure_and_enable.assert_not_called()
    else:
        controller.manager.apply_and_save_recipe.assert_not_called()
        controller.window._do_enable_items.assert_not_called()
        controller.window._check_structure_and_enable.assert_called_once_with(game, [next_item])


def test_rerun_fomod_installer_archive_missing(controller, monkeypatch, tmp_path, test_plugin):
    config = MagicMock()
    config.get_game_download_dir.return_value = tmp_path
    monkeypatch.setattr(lifecycle, "get_config", lambda: config)
    controller.rerun_fomod_installer(test_plugin.game_id, make_item("missing"))
    assert len(controller.toasts) == 1
    assert "re-download" in controller.toasts[0].lower()


def test_rerun_fomod_installer_close_removes_temporary_extraction(
    controller, monkeypatch, tmp_path, test_plugin
):
    game = test_plugin.game_id
    item = make_item("reconfigure")
    staging = tmp_path / "staging"
    staging.mkdir()
    prior = staging / "previous.txt"
    prior.write_text("previous installation")
    source = tmp_path / "source"
    make_fomod(source, "SelectExactlyOne")
    with ZipFile(tmp_path / item.active_file_name, "w") as archive:
        for member in source.rglob("*"):
            if member.is_file():
                archive.write(member, member.relative_to(source))
    config = MagicMock()
    config.get_game_download_dir.return_value = tmp_path
    monkeypatch.setattr(lifecycle, "get_config", lambda: config)
    monkeypatch.setattr(lifecycle, "get_mod_staging_dir", lambda *args, **kwargs: staging)

    controller.rerun_fomod_installer(game, item)
    dialog = get_dialog(controller, FOMODInstallerDialog)
    assert list(tmp_path.glob("staging.rerun_tmp.*"))
    dialog.close()
    assert not list(tmp_path.glob("staging.rerun_tmp.*"))
    assert prior.read_text() == "previous installation"
    controller.manager.enable_mod.assert_not_called()
    assert len(controller.toasts) == 1


def test_fomod_queue_and_rerun_resolve_active_profile_in_worker(
    controller, monkeypatch, test_plugin, tmp_path
):
    """FOMOD queue and rerun resolve active profile ID in background workers for recipe lookup."""
    game = test_plugin.game_id
    (test_plugin.deployment_root / "External.BIN").touch()
    item = make_item("profiled_fomod")
    staging = tmp_path / "staging"
    make_fomod(staging, "SelectExactlyOne")

    source = tmp_path / "source"
    make_fomod(source, "SelectExactlyOne")
    with ZipFile(tmp_path / item.active_file_name, "w") as archive:
        for member in source.rglob("*"):
            if member.is_file():
                archive.write(member, member.relative_to(source))

    profile_recipe = StagingRecipe(
        game_id=game,
        mod_uid=str(item.mod_uid),
        profile_id="prof_custom",
        recipe_type=RecipeType.FOMOD,
        fomod_selections={"Patches": ["Extra"]},
    )
    controller.manager.get_active_profile.return_value = {"profile_id": "prof_custom"}
    controller.manager.resolve_staging_recipe.side_effect = lambda _g, _uid, profile_id="", **_kw: (
        profile_recipe if profile_id == "prof_custom" else None
    )

    config = MagicMock()
    config.get_game_download_dir.return_value = tmp_path
    monkeypatch.setattr(lifecycle, "get_config", lambda: config)
    monkeypatch.setattr(lifecycle, "get_mod_staging_dir", lambda *_a, **_kw: staging)

    # Queue execution must not query profile on calling thread; worker resolves profile_id
    queued: list[tuple] = []
    monkeypatch.setattr(
        lifecycle,
        "run_in_background",
        lambda task, on_success=None, on_error=None, **_kw: queued.append(
            (task, on_success, on_error)
        ),
    )

    controller._process_fomod_queue(game, [item], [])
    controller.manager.get_active_profile.assert_not_called()
    task, on_success, _ = queued.pop()
    on_success(task())
    controller.manager.resolve_staging_recipe.assert_called_with(
        game,
        item.mod_uid,
        profile_id="prof_custom",
        title=item.title,
        file_name=item.active_file_name,
    )
    dialog = get_dialog(controller, FOMODInstallerDialog)
    # Advance through step 1 (Core) and step 2 (Patches); profile_recipe pre-selects Extra
    dialog.btn_next.emit("clicked")
    dialog.btn_next.emit("clicked")
    install_task, install_success, _ = queued.pop()
    install_success(install_task())
    assert (staging / "archive" / "extra.txt").read_text() == "extra.txt"

    # Rerun also resolves active profile inside background worker
    controller.manager.get_active_profile.reset_mock()
    controller.manager.resolve_staging_recipe.reset_mock()
    controller.rerun_fomod_installer(game, item)
    controller.manager.get_active_profile.assert_not_called()
    task, on_success, _ = queued.pop()
    on_success(task())
    controller.manager.resolve_staging_recipe.assert_called_with(
        game,
        item.mod_uid,
        profile_id="prof_custom",
        title=item.title,
        file_name=item.active_file_name,
    )
    rerun_dialog = get_dialog(controller, FOMODInstallerDialog)
    rerun_dialog.btn_next.emit("clicked")
    rerun_dialog.btn_next.emit("clicked")
    reinstall_task, reinstall_success, _ = queued.pop()
    reinstall_success(reinstall_task())
    assert (staging / "archive" / "extra.txt").read_text() == "extra.txt"
    saved_rerun_recipe = controller.manager.save_staging_recipe.call_args.args[0]
    assert saved_rerun_recipe.profile_id == "prof_custom"
