"""Context-menu workflows across mixed selections and provider capabilities."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from gi.repository import Gio

from dunamodmanager.core.i18n import translate
from dunamodmanager.core.models import ModStatus
from dunamodmanager.core.services.batch_mod_service import BatchResult
from dunamodmanager.gui.controllers.game_launcher import GameLauncher
from dunamodmanager.gui.controllers.mod_actions import ModActionsController
from dunamodmanager.gui.controllers.update_checker import UpdateCheckController
from dunamodmanager.gui.menus import build_mod_context_menu
from dunamodmanager.gui.models import ModItem


def make_mod(uid, status=ModStatus.DOWNLOADED, source="nexus", **kwargs):
    return ModItem(
        mod_uid=uid,
        title=uid,
        source=source,
        provider_mod_id=uid,
        active_file_name=f"{uid}.zip",
        files=[{"file_name": f"{uid}.zip", "status": status, **kwargs.pop("file", {})}],
        **kwargs,
    )


def menu_entries(model, path=()):
    """Read actionable menu entries with their navigation path and target."""
    entries = []
    for index in range(model.get_n_items()):
        action = model.get_item_attribute_value(index, "action", None)
        if action:
            entries.append(
                (path, action.get_string(), model.get_item_attribute_value(index, "target", None))
            )
        section = model.get_item_link(index, "section")
        if section is not None:
            entries.extend(menu_entries(section, path))
        submenu = model.get_item_link(index, "submenu")
        if submenu is not None:
            label = model.get_item_attribute_value(index, "label", None).get_string()
            entries.extend(menu_entries(submenu, (*path, label)))
    return entries


def build_menu(items, inactive=False):
    window = SimpleNamespace(is_viewing_inactive_profile=inactive, manager=MagicMock())
    popover = build_mod_context_menu(
        window, items, items[0] if items else None, "test_game", (0, 0)
    )
    assert not window.manager.mock_calls
    return menu_entries(popover.get_menu_model())


def activate_entry(entries, action_name, handler):
    matching = [(action, target) for _, action, target in entries if action == f"win.{action_name}"]
    assert len(matching) == 1
    action, target = matching[0]
    group = Gio.SimpleActionGroup()
    registered = Gio.SimpleAction.new(action_name, target.get_type())
    registered.connect("activate", handler)
    group.add_action(registered)
    group.activate_action(action.removeprefix("win."), target)


def synchronous_runner(task, on_success=None, on_error=None, *, heavy=False):
    try:
        result = task()
    except Exception as error:
        on_error(error)
    else:
        on_success(result)


@pytest.mark.parametrize("batch", [False, True])
def test_menu_groups_workflows_and_keeps_frequent_actions_direct(batch):
    item = make_mod(
        "first", file={"is_outdated": True, "update_file_id": "new-file"}, needs_repair=True
    )
    entries = build_menu([item, make_mod("second")] if batch else [item])
    paths = {action: path for path, action, _ in entries}
    for action in ("enable_mod", "stage_mod", "update_mod", "check_update_mod"):
        assert paths[f"win.{action}"] == ()
    assert paths["win.check_integrity_mod"] == (translate("ui.menus.mod.maintenance"),)
    assert paths["win.repair_mod"] == (translate("ui.menus.mod.maintenance"),)
    assert paths["win.fetch_requirements_mod"] == (translate("ui.menus.mod.dependencies"),)
    assert paths["win.endorse_mod"] == (translate("ui.menus.mod.links_community"),)
    tags_action = "batch_add_tags_mod" if batch else "manage_tags_mod"
    assert paths[f"win.{tags_action}"] == (translate("ui.menus.mod.tags"),)
    if batch:
        assert "win.open_properties_mod" not in paths
        assert "win.show_dl" not in paths
    else:
        assert paths["win.open_properties_mod"] == ()
        assert paths["win.show_dl"] == (translate("ui.menus.mod.files"),)
    actions = [action for _, action, _ in entries]
    assert actions.index("win.update_mod") < actions.index("win.check_update_mod")
    assert actions[-1] == "win.delete_mod"


@pytest.mark.parametrize(
    ("status", "tool", "isolated", "expected"),
    [
        (ModStatus.DOWNLOADED, False, False, {"enable", "stage"}),
        (ModStatus.DISABLED, False, False, {"enable", "unstage"}),
        (ModStatus.STAGED, False, False, {"enable", "unstage"}),
        (ModStatus.ENABLED, False, False, {"disable", "unstage"}),
        (ModStatus.DOWNLOADED, True, False, {"enable"}),
        (ModStatus.ACTIVE_TOOL, True, False, {"disable", "unstage"}),
        (ModStatus.DOWNLOADED, True, True, {"enable"}),
        (ModStatus.ACTIVE_TOOL, True, True, {"disable"}),
        (ModStatus.CORRUPTED, False, False, set()),
    ],
)
@pytest.mark.parametrize("batch", [False, True])
def test_state_actions_respect_mod_and_tool_capabilities(status, tool, isolated, expected, batch):
    items = [make_mod("first", status, is_tool=tool, is_isolated_tool=isolated)]
    if batch:
        items.append(make_mod("second", status, is_tool=tool, is_isolated_tool=isolated))
    actions = {action for _, action, _ in build_menu(items)}
    for action in ("enable", "disable", "stage", "unstage"):
        assert (f"win.{action}_mod" in actions) == (action in expected)


@pytest.mark.parametrize("batch", [False, True])
def test_inactive_profile_only_exposes_state_toggles(batch):
    items = [make_mod("enabled", ModStatus.ENABLED)]
    if batch:
        items.append(make_mod("downloaded"))
    actions = {action for _, action, _ in build_menu(items, inactive=True)}
    assert "win.disable_mod" in actions
    assert ("win.enable_mod" in actions) == batch
    assert "win.stage_mod" not in actions
    assert "win.unstage_mod" not in actions


def test_empty_selection_has_no_actions():
    assert build_menu([]) == []


def test_no_active_file_has_no_lifecycle_actions():
    item = ModItem(mod_uid="missing", title="Missing archive", source="offsite")
    actions = {action for _, action, _ in build_menu([item])}
    assert not actions.intersection(
        {f"win.{a}_mod" for a in ("enable", "disable", "stage", "unstage")}
    )


def test_menu_updates_staging_actions_after_status_changes():
    item = make_mod("mod")
    for status in (ModStatus.DOWNLOADED, ModStatus.DISABLED, ModStatus.DOWNLOADED):
        item.update_file_status(item.active_file_name, status)
        actions = {action for _, action, _ in build_menu([item])}
        assert ("win.stage_mod" in actions) == (status == ModStatus.DOWNLOADED)
        assert ("win.unstage_mod" in actions) == (status == ModStatus.DISABLED)


@pytest.mark.parametrize(
    ("source", "requirements_synced", "can_fetch_requirements"),
    [
        ("offsite", False, False),
        ("github", False, False),
        ("thunderstore", False, True),
        ("thunderstore", True, False),
    ],
)
def test_non_nexus_batch_menu_respects_provider_capabilities(
    source, requirements_synced, can_fetch_requirements
):
    items = [make_mod("first", source=source), make_mod("second", source=source)]
    for item in items:
        item.has_requirements_synced = requirements_synced

    entries = build_menu(items)
    actions = {action for _, action, _ in entries}
    assert "win.endorse_mod" not in actions
    assert ("win.fetch_requirements_mod" in actions) == can_fetch_requirements
    if source == "offsite":
        assert "win.check_update_mod" not in actions


@pytest.mark.parametrize("failure", [False, True])
def test_mixed_provider_community_action_only_submits_nexus_mods(monkeypatch, failure):
    items = [make_mod("local", source="offsite"), make_mod("remote")]
    window = MagicMock()
    window._get_selected_mods.return_value = items
    window.manager.batch_nexus_action.return_value = (1, 0, None)
    if failure:
        window.manager.batch_nexus_action.side_effect = ConnectionError("Connection lost")
    monkeypatch.setattr(
        "dunamodmanager.gui.controllers.mod_actions.nexus.run_in_background", synchronous_runner
    )
    controller = ModActionsController(window)
    activate_entry(build_menu(items), "endorse_mod", controller.on_endorse_mod)
    assert window.manager.batch_nexus_action.call_args.kwargs["mod_uids"] == ["remote"]
    assert window.show_toast.call_count == 2
    controller.cleanup()


@pytest.mark.parametrize("action", ["stage", "unstage", "disable"])
@pytest.mark.parametrize("failure", [False, True])
def test_batch_state_actions_filter_targets_and_handle_completion(
    monkeypatch, test_plugin, action, failure
):
    eligible = make_mod(
        "eligible", ModStatus.DOWNLOADED if action == "stage" else ModStatus.ENABLED
    )
    skipped = make_mod("skipped", ModStatus.ENABLED if action == "stage" else ModStatus.DOWNLOADED)
    isolated = make_mod("isolated", ModStatus.ACTIVE_TOOL, is_tool=True, is_isolated_tool=True)
    items = [eligible, skipped]
    if action == "stage":
        items.extend(
            [make_mod("staged", ModStatus.STAGED), make_mod("disabled", ModStatus.DISABLED)]
        )
    if action != "disable":
        items.append(isolated)
    window = MagicMock()
    window.begin_busy.side_effect = window.spinner.start
    window.end_busy.side_effect = window.spinner.stop
    window.is_viewing_inactive_profile = False
    window._get_selected_mods.return_value = items
    window.manager.get_active_profile.return_value = {"profile_id": "active"}
    window.viewed_profile_id = "active"
    window._confirm_active_dependents_impact.side_effect = (
        lambda game, ids, operation, callback, **kwargs: callback()
    )
    operation = getattr(window.manager, f"{action}_mods_batch")
    operation.return_value = BatchResult(successful=[eligible], failed=[])
    if failure:
        operation.side_effect = OSError("No space left on device")
    monkeypatch.setattr(
        "dunamodmanager.gui.controllers.mod_actions.lifecycle.run_in_background", synchronous_runner
    )
    controller = ModActionsController(window)
    controller.schedule_collision_check = MagicMock()
    activate_entry(build_menu(items), f"{action}_mod", getattr(controller, f"on_{action}_mod"))
    assert operation.call_args.args[1] == [eligible]
    window.spinner.start.assert_not_called()
    window.spinner.stop.assert_not_called()
    window.start_batch_task.assert_called_once()
    window.finish_batch_task.assert_called_once()
    task_id = {"stage": "staging", "unstage": "unstaging", "disable": "disabling"}[action]
    assert window.start_batch_task.call_args.args[0] == task_id
    assert window.finish_batch_task.call_args.args[0] == task_id
    if failure:
        window._refresh_items_batch.assert_not_called()
        window.show_toast.assert_called_once()
    else:
        assert window._refresh_items_batch.call_args.args[0] == [eligible]
    controller.cleanup()


def test_batch_enable_only_passes_disabled_mods_to_enable_workflow():
    disabled = make_mod("disabled", ModStatus.DISABLED)
    enabled = make_mod("enabled", ModStatus.ENABLED)
    items = [disabled, enabled]
    window = MagicMock()
    window.begin_busy.side_effect = window.spinner.start
    window.end_busy.side_effect = window.spinner.stop
    window.is_viewing_inactive_profile = False
    window._get_selected_mods.return_value = items
    controller = ModActionsController(window)
    activate_entry(build_menu(items), "enable_mod", controller.on_enable_mod)
    assert window._check_structure_and_enable.call_args.args[1] == [disabled]
    controller.cleanup()


@pytest.mark.parametrize("action", ["repair", "ignore_repair"])
def test_batch_repair_actions_only_submit_damaged_mods(action):
    damaged = make_mod("damaged", needs_repair=True)
    healthy = make_mod("healthy")
    window = MagicMock()
    window._get_selected_mods.return_value = [damaged, healthy]
    controller = GameLauncher(window)
    activate_entry(
        build_menu([damaged, healthy]), f"{action}_mod", getattr(controller, f"on_{action}_mod")
    )
    _, repair_ids, ignore_ids = window._on_repair_dialog_finished.call_args.args
    assert repair_ids == (["damaged"] if action == "repair" else [])
    assert ignore_ids == (["damaged"] if action == "ignore_repair" else [])


def test_batch_update_still_opens_update_urls_for_available_updates():
    outdated = make_mod("outdated", file={"is_outdated": True, "update_file_id": "new-file"})
    current = make_mod("current")
    missing_file = make_mod("missing-file", file={"is_outdated": True})
    items = [outdated, current, missing_file]
    window = MagicMock()
    window._get_selected_mods.return_value = items
    controller = UpdateCheckController(window)
    activate_entry(build_menu(items), "update_mod", controller.on_update_mod)
    window._open_update_urls.assert_called_once_with([outdated])
    assert not window.manager.mock_calls
    controller.cleanup()


def test_unavailable_update_is_not_offered():
    item = make_mod("outdated", file={"is_outdated": True})
    assert "win.update_mod" not in {action for _, action, _ in build_menu([item])}


@pytest.mark.parametrize("batch", [False, True])
def test_right_click_on_visible_table_keeps_full_menu_accessible(batch):
    from gi.repository import GLib, Graphene, Gtk

    from dunamodmanager.gui.views.mod_column_view import ModColumnView
    from tests.async_helpers import wait_until

    items = [make_mod("enabled", ModStatus.ENABLED)]
    if batch:
        items.append(make_mod("downloaded"))
    else:
        items[0].files.append({"file_name": "previous.zip", "status": ModStatus.DOWNLOADED})
    controller_window = MagicMock()
    controller_window.is_viewing_inactive_profile = False
    controller_window._get_selected_mods.return_value = items
    view = ModColumnView(window=controller_window)
    view.populate_items(items, progressive=False)
    root = Gtk.Window(default_width=720, default_height=700)
    root.set_child(view)
    list_item = MagicMock(spec=Gtk.ListItem)
    list_item.get_item.return_value = items[0]
    list_item.get_position.return_value = 0
    retained_menu = None
    retained_surface = None
    try:
        # Exercise a real right-click lifecycle after the existing table has been mapped.
        Gtk.Widget.set_visible(root, True)
        wait_until(lambda: view.column_view.get_mapped() and view.column_view.get_width() > 0)
        for _ in range(2):
            view.on_right_click(list_item, coords=(100.0, 150.0))
            menu = view._active_mod_popover
            assert menu is not None
            settled = False

            def model_ready():
                nonlocal settled
                settled = True
                return GLib.SOURCE_REMOVE

            GLib.idle_add(model_ready)
            scroller = menu.get_child()
            assert isinstance(scroller, Gtk.ScrolledWindow)
            adjustment = scroller.get_vadjustment()
            wait_until(
                lambda: (
                    settled
                    and menu.get_mapped()
                    and adjustment.get_upper() > 0
                    and adjustment.get_upper() == adjustment.get_page_size()
                )
            )
            if retained_menu is None:
                retained_menu = menu
                retained_surface = menu.get_surface()
                assert retained_surface is not None
            assert menu is retained_menu
            assert menu.get_surface() == retained_surface
            assert any(
                action == "win.delete_mod" for _, action, _ in menu_entries(menu.get_menu_model())
            )

            _, rect = menu.get_pointing_to()
            translated, point = menu.get_parent().compute_point(
                view.column_view, Graphene.Point().init(rect.x, rect.y)
            )
            assert translated
            assert (point.x, point.y) == pytest.approx((100.0, 150.0), abs=1.0)
            view._dismiss_context_menu()
            assert not menu.get_visible()
            assert menu.get_parent() is view
            assert menu.get_surface() == retained_surface
    finally:
        view.clear_items()
        view._on_view_destroy()
        if retained_menu is not None:
            assert retained_menu.get_parent() is None
            assert retained_menu.get_surface() is None
        root.destroy()


def test_local_version_actions_target_one_local_mod_in_active_profile():
    local = make_mod("sample", source="offsite", file={"local_version": "same"})
    local.files.append({"file_name": "other.zip", "local_version": "same", "status": "Downloaded"})
    remote = make_mod("remote")

    def targets(items, action, inactive=False):
        return [
            target.unpack() for _, name, target in build_menu(items, inactive) if name == action
        ]

    add = "win.add_local_version"
    assert targets([local], add) == [(local.group_id, False), (local.group_id, True)]
    assert targets([local], "win.set_active_version") == [
        (local.group_id, "sample.zip"),
        (local.group_id, "other.zip"),
    ]
    assert not targets([local], add, inactive=True)
    assert not targets([remote], add)
    assert not targets([local, remote], add)
