"""Behavioral lifecycle and reclamation checks for library widgets."""

from __future__ import annotations

import sys
import weakref
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import MagicMock

import gi

from dunamodmanager.core.events import EventBus
from dunamodmanager.core.i18n import translate
from dunamodmanager.core.models.enums import ModStatus
from dunamodmanager.core.plugins.registry import plugin_registry
from dunamodmanager.gui.library_pane import games_section
from dunamodmanager.gui.mod_details.file_structure import FileStructureWidget
from dunamodmanager.gui.mod_details.pane import ModDetailsPane
from dunamodmanager.gui.mod_details.requirements_section import (
    ModRequirementsSection,
    RequirementCardRow,
)
from dunamodmanager.gui.models import ModItem

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Gtk  # noqa: E402

from tests.async_helpers import find_widgets, reclaim_weakrefs  # noqa: E402


def _iter_descendants(widget: Gtk.Widget) -> list[Gtk.Widget]:
    found: list[Gtk.Widget] = []
    stack: list[Gtk.Widget] = [widget]
    seen: set[int] = set()
    while stack:
        current = stack.pop()
        ident = id(current)
        if ident in seen:
            continue
        seen.add(ident)
        found.append(current)
        if isinstance(current, Gtk.Expander):
            exp_child = current.get_child()
            if exp_child is not None:
                stack.append(exp_child)
        child = current.get_first_child()
        while child is not None:
            stack.append(child)
            child = child.get_next_sibling()
    return found


def _collect_leaf_file_labels(widget: FileStructureWidget) -> set[str]:
    descendants = _iter_descendants(widget)
    folder_headers = {
        desc.get_label_widget() for desc in descendants if isinstance(desc, Gtk.Expander)
    }
    names: set[str] = set()
    for desc in descendants:
        if (
            isinstance(desc, Gtk.Box)
            and desc.get_orientation() == Gtk.Orientation.HORIZONTAL
            and desc not in folder_headers
        ):
            first = desc.get_first_child()
            second = first.get_next_sibling() if first is not None else None
            if isinstance(first, Gtk.Image) and isinstance(second, Gtk.Label):
                names.add(second.get_text())
    return names


def _find_more_button(widget: FileStructureWidget) -> Gtk.Button | None:
    child = widget.get_first_child()
    while child is not None:
        if isinstance(child, Gtk.Button):
            return child
        child = child.get_next_sibling()
    return None


def _collect_popover_buttons(popover: Gtk.Popover) -> dict[str, Gtk.Button]:
    buttons: dict[str, Gtk.Button] = {}
    root = popover.get_child()
    if root is None:
        return buttons
    for desc in _iter_descendants(root):
        if isinstance(desc, Gtk.Button):
            label = desc.get_label()
            if label:
                buttons[label] = desc
    return buttons


def _run_queued(job: tuple) -> None:
    task, on_success, on_error = job
    with ThreadPoolExecutor(max_workers=1) as executor:
        try:
            result = executor.submit(task).result(timeout=10)
        except Exception as exc:
            if on_error is None:
                raise
            on_error(exc)
        else:
            if on_success is not None:
                on_success(result)


def _make_item(uid: str, title: str) -> ModItem:
    return ModItem(
        mod_uid=uid,
        title=title,
        files=[{"file_name": f"{title.lower().replace(' ', '_')}.zip", "status": ModStatus.STAGED}],
        active_file_name=f"{title.lower().replace(' ', '_')}.zip",
    )


def test_sidebar_game_rows_and_banners_reclaim_after_switches_and_cleanup(monkeypatch):
    game_ids = ["test_game_a", "test_game_b"]
    settings = SimpleNamespace(active_game_id=game_ids[0])
    settings.get_active_game_id = lambda: settings.active_game_id
    monkeypatch.setattr(games_section, "config", settings)
    monkeypatch.setattr(
        plugin_registry,
        "get_plugin",
        lambda game_id: SimpleNamespace(display_name=game_id, domain_name=game_id),
    )
    cover_loads = []
    monkeypatch.setattr(
        games_section.texture_cache,
        "load_game_cover_async",
        lambda _plugin, loaded, _width, _height: cover_loads.append(loaded),
    )
    monkeypatch.setattr(
        games_section,
        "run_in_background",
        lambda task, on_success, on_error: _run_queued((task, on_success, on_error)),
    )
    window = SimpleNamespace(
        launch_game_btn=Gtk.Button(), profile_btn=Gtk.Button(), manager=MagicMock()
    )
    window.manager.db.get_game_loadout_metrics.return_value = {"total_mods": 0, "enabled_mods": 0}
    nav_list = Gtk.ListBox()
    section = games_section.GamesSection(window=window, nav_list=nav_list)
    retired_widgets = []

    try:
        initial_switcher_ref = None
        initial_row_ref = None
        initial_banner_ptr = None
        for game_id in game_ids * 3:
            settings.active_game_id = game_id
            section.refresh_game_list(known_games=game_ids)

            switcher = nav_list.get_row_at_index(0)
            row = nav_list.get_selected_row()
            assert isinstance(switcher, Gtk.ListBoxRow)
            assert isinstance(row, Gtk.ListBoxRow)
            assert row.game_id == game_id
            banner = row.get_child().get_first_child()
            assert isinstance(banner, Gtk.AspectFrame)
            assert banner.get_child() is not None
            assert window.launch_game_btn.is_ancestor(row)
            assert window.profile_btn.is_ancestor(row)
            if initial_switcher_ref is None:
                initial_switcher_ref = weakref.ref(switcher)
                initial_row_ref = weakref.ref(row)
                initial_banner_ptr = hash(banner)
            else:
                assert switcher is initial_switcher_ref()
                assert row is initial_row_ref()
                assert hash(banner) == initial_banner_ptr
            retired_widgets.extend((weakref.ref(switcher), weakref.ref(row), weakref.ref(banner)))
            del switcher, row, banner
    finally:
        section.cleanup()

    section.cleanup()
    reclaim_weakrefs(*retired_widgets)
    assert all(ref() is None for ref in retired_widgets)
    assert window.launch_game_btn.get_parent() is None
    assert window.profile_btn.get_parent() is None
    # Keep the queued callbacks alive through collection, then deliver them after teardown.
    assert len(cover_loads) == len(game_ids) * 3
    for loaded in cover_loads:
        loaded(None)


def test_sidebar_finalization_reclaims_section_without_callback_errors(monkeypatch):
    bus = EventBus()
    monkeypatch.setattr(games_section, "event_bus", bus)
    callback_errors = []
    monkeypatch.setattr(
        sys, "excepthook", lambda _kind, error, _tb: callback_errors.append(str(error))
    )

    window = SimpleNamespace()
    nav_list = Gtk.ListBox()
    window.games_section = games_section.GamesSection(window=window, nav_list=nav_list)
    section_ref = weakref.ref(window.games_section)
    list_ref = weakref.ref(nav_list)

    bus.clear()
    del window, nav_list
    reclaim_weakrefs(section_ref, list_ref)

    assert not callback_errors
    assert section_ref() is None
    assert list_ref() is None


def test_file_structure_widget_reclaims_capped_and_lazy_trees_and_preserves_all_paths():
    paths_60 = [f"root/sub_{i // 10:02d}/file_{i:03d}.bin" for i in range(60)]
    paths_150 = [f"root/group_{i // 15:02d}/sub_{i % 3:02d}/asset_{i:04d}.bin" for i in range(150)]
    expected_leaf_names = {p.rsplit("/", 1)[-1] for p in paths_150}

    # Control: uncapped 60-file tree reclaims after cleanup and standalone release.
    w60 = FileStructureWidget(paths_60)
    assert _find_more_button(w60) is None
    ref60 = weakref.ref(w60)
    del w60
    reclaim_weakrefs(ref60)
    assert ref60() is None

    # Capped 150-file tree: shows localized cap prompt and reclaims cleanly without manual clear.
    w150_capped = FileStructureWidget(paths_150)
    more_btn = _find_more_button(w150_capped)
    assert more_btn is not None
    btn_label = more_btn.get_child()
    assert isinstance(btn_label, Gtk.Label)
    assert btn_label.get_text() == translate(
        "ui.mod_details.showing_first_files",
        count=FileStructureWidget.INITIAL_FILE_LIMIT,
        total=150,
    )
    capped_ref = weakref.ref(w150_capped)
    more_btn_ref = weakref.ref(more_btn)
    del btn_label, more_btn, w150_capped
    reclaim_weakrefs(capped_ref, more_btn_ref)
    assert capped_ref() is None
    assert more_btn_ref() is None

    # Lazy show-all 150-file tree: preserves every path via lazy expansion and reclaims cleanly.
    w150_lazy = FileStructureWidget(paths_150)
    more_btn = _find_more_button(w150_lazy)
    assert more_btn is not None
    more_btn.emit("clicked")
    assert _find_more_button(w150_lazy) is None
    assert len(w150_lazy._deferred_subtrees) > 0

    first_deferred_exp = next(iter(w150_lazy._deferred_subtrees))
    deferred_exp_ref = weakref.ref(first_deferred_exp)
    first_deferred_exp.set_expanded(True)
    assert first_deferred_exp not in w150_lazy._deferred_subtrees

    # Expanding everything materializes every single one of the 150 source paths.
    w150_lazy.expand_all()
    assert len(w150_lazy._deferred_subtrees) == 0
    expanders = [w for w in _iter_descendants(w150_lazy) if isinstance(w, Gtk.Expander)]
    assert expanders and all(exp.get_expanded() for exp in expanders)
    del expanders
    assert _collect_leaf_file_labels(w150_lazy) == expected_leaf_names

    # Re-enter lazy state, call idempotent cleanup twice, and confirm weakref reclamation.
    w150_lazy.set_paths(paths_150)
    more_btn_2 = _find_more_button(w150_lazy)
    assert more_btn_2 is not None
    more_btn_2.emit("clicked")
    assert len(w150_lazy._deferred_subtrees) > 0
    lazy_ref = weakref.ref(w150_lazy)
    w150_lazy.cleanup()
    w150_lazy.cleanup()
    assert w150_lazy.is_cleaned_up
    assert len(w150_lazy._deferred_subtrees) == 0
    assert w150_lazy.get_first_child() is None
    del first_deferred_exp, more_btn, more_btn_2, w150_lazy
    reclaim_weakrefs(lazy_ref, deferred_exp_ref)
    assert lazy_ref() is None
    assert deferred_exp_ref() is None


def test_file_structure_stale_callbacks_are_ignored_after_replacement_and_cleanup():
    paths_150 = [f"root/group_{i // 15:02d}/sub_{i % 3:02d}/asset_{i:04d}.bin" for i in range(150)]
    widget = FileStructureWidget(paths_150)
    stale_more_btn = _find_more_button(widget)
    assert stale_more_btn is not None

    # Replace tree contents; clicking the detached show-more button must not repopulate old paths.
    widget.set_paths(["only_new.txt"])
    assert _collect_leaf_file_labels(widget) == {"only_new.txt"}
    stale_more_btn.emit("clicked")
    assert _collect_leaf_file_labels(widget) == {"only_new.txt"}

    # Enter lazy show-all state, keep a reference to a deferred expander, then clean up.
    widget.set_paths(paths_150)
    more_btn = _find_more_button(widget)
    assert more_btn is not None
    more_btn.emit("clicked")
    stale_expander = next(iter(widget._deferred_subtrees))
    stale_sub_box = stale_expander.get_child()
    assert isinstance(stale_sub_box, Gtk.Box)
    assert stale_sub_box.get_first_child() is None

    widget.cleanup()
    stale_expander.set_expanded(True)
    assert stale_sub_box.get_first_child() is None

    # Subsequent mutators on a cleaned-up widget must be no-ops.
    widget.set_paths(["ignored_after_cleanup.txt"])
    widget.expand_all()
    widget.collapse_all()
    assert widget.get_first_child() is None


def test_file_structure_selectable_reclaims_cleanly_and_toggles_deferred_subtrees():
    paths = [f"root/group_{i // 15:02d}/sub_{i % 3:02d}/asset_{i:04d}.bin" for i in range(150)]
    events: list[set[str]] = []
    widget = FileStructureWidget()
    widget.set_paths(
        paths,
        selectable=True,
        excluded_paths={"root/group_00/sub_00/asset_0000.bin"},
        on_exclusions_changed=lambda ex: events.append(set(ex)),
    )

    # Toggling the top folder toggles all 150 files (including capped/deferred ones)
    root_check, _lbl, descendants = widget._folder_checks["root"]
    assert len(descendants) == 150
    assert root_check.get_inconsistent() is True
    root_check.set_active(True)
    assert widget.get_file_counts() == (150, 150)
    assert root_check.get_inconsistent() is False
    root_check.set_active(False)
    assert widget.get_file_counts() == (0, 150)
    assert len(events) >= 2

    widget_ref = weakref.ref(widget)
    check_ref = weakref.ref(root_check)
    widget.cleanup()
    del root_check, _lbl, descendants, widget
    reclaim_weakrefs(widget_ref, check_ref)
    assert widget_ref() is None
    assert check_ref() is None


def test_requirements_popovers_reclaim_on_replacement_reset_and_cleanup(monkeypatch):
    manager = MagicMock()
    item = _make_item("00000000-0000-4000-8000-000000000101", "Host Mod")
    section = ModRequirementsSection(
        manager=manager,
        get_current_item=lambda: item,
        get_root_window=lambda: None,
    )

    card_refs: list[weakref.ref[RequirementCardRow]] = []
    shared_popover_ref: weakref.ref[Gtk.Popover] | None = None

    for cycle in range(5):
        req_entry = {
            "req_mod_uid": f"00000000-0000-4000-8000-0000000002{cycle:02d}",
            "req_mod_name": f"Dependency <{cycle}> & Base",
            "notes": f"Requires & validates <v{cycle}>",
            "status": "disabled",
            "url": f"https://example.invalid/mod/{cycle}",
            "is_aliased": cycle % 2 == 1,
            "local_mod_title": f"Local Alias <{cycle}>",
        }
        section.populate_requirements(([req_entry], []), item, "test_game", True)
        (row,) = find_widgets(section, RequirementCardRow)
        assert row.btn_more is not None
        # Hostile markup characters remain safely escaped in rendered labels.
        assert f"<{cycle}>" in row.title_label.get_text()
        row.btn_more.emit("clicked")
        popover = section._quick_actions_popover
        assert isinstance(popover, Gtk.Popover)
        if shared_popover_ref is None:
            shared_popover_ref = weakref.ref(popover)
        else:
            assert shared_popover_ref() is popover
        card_refs.append(weakref.ref(row))
        del popover, row

    # Replacing rows in populate_requirements must release all earlier cards while retaining
    # the section-owned popover across reloads.
    reclaim_weakrefs(*card_refs[:-1])
    assert sum(r() is not None for r in card_refs[:-1]) == 0
    assert card_refs[-1]() is not None
    assert shared_popover_ref is not None
    assert shared_popover_ref() is not None

    # reset_to_empty must release the final active card while keeping the popover for reuse.
    section.reset_to_empty()
    reclaim_weakrefs(*card_refs)
    assert sum(r() is not None for r in card_refs) == 0
    assert shared_popover_ref() is not None

    # Idempotent section cleanup releases the shared popover and reclaims the section itself.
    section_ref = weakref.ref(section)
    section.cleanup()
    section.cleanup()
    assert section.is_cleaned_up
    del section
    reclaim_weakrefs(section_ref, shared_popover_ref)
    assert section_ref() is None
    assert shared_popover_ref() is None


def test_requirements_live_quick_actions_and_stale_callback_isolation(monkeypatch):
    jobs: list[tuple] = []
    monkeypatch.setattr(
        "dunamodmanager.gui.mod_details.requirements_section.run_in_background",
        lambda task, on_success=None, on_error=None: jobs.append((task, on_success, on_error)),
    )

    opened_urls: list[str] = []
    monkeypatch.setattr(
        "dunamodmanager.gui.mod_details.requirements_section.open_url",
        lambda url: opened_urls.append(url),
    )

    manager = MagicMock()
    manager.has_mod_requirements_synced.return_value = True
    manager.get_dependency_status.return_value = []
    manager.get_mod_dlc_requirements.return_value = []
    root_win = MagicMock()

    item = _make_item("00000000-0000-4000-8000-000000000301", "Primary Mod")
    section = ModRequirementsSection(
        manager=manager,
        get_current_item=lambda: item,
        get_root_window=lambda: root_win,
    )

    req_uid = "00000000-0000-4000-8000-000000000302"
    req_entry = {
        "req_mod_uid": req_uid,
        "req_mod_name": "Shared Framework",
        "notes": "Needed at runtime",
        "status": "disabled",
        "url": "https://example.invalid/framework",
        "is_aliased": True,
        "effective_req_uid": "00000000-0000-4000-8000-000000000303",
        "local_mod_title": "Local Framework",
    }
    section.populate_requirements(([req_entry], []), item, "test_game", True)
    (card,) = find_widgets(section, RequirementCardRow)
    assert card.btn_jump is not None
    assert card.btn_link is not None
    assert card.btn_more is not None
    card.btn_more.emit("clicked")
    popover = section._quick_actions_popover
    assert isinstance(popover, Gtk.Popover)
    pop_buttons = _collect_popover_buttons(popover)

    # Live quick actions work while card is mounted.
    stale_jump = card.btn_jump
    stale_link = card.btn_link
    stale_jump.emit("clicked")
    root_win.select_mod_by_id.assert_called_once_with("00000000-0000-4000-8000-000000000303")
    stale_link.emit("clicked")
    assert opened_urls == ["https://example.invalid/framework"]

    optional_btn = pop_buttons[translate("ui.mod_details.quick_actions.rule_optional")]
    remove_btn = pop_buttons[translate("ui.mod_details.quick_actions.remove_req")]
    (remove_all_btn,) = [
        button
        for button in find_widgets(section, Gtk.Button)
        if button.get_tooltip_text() == translate("ui.mod_details.remove_requirements")
    ]
    optional_btn.emit("clicked")
    assert len(jobs) == 1
    _run_queued(jobs.pop(0))
    manager.set_requirement_override.assert_called_once_with(
        "test_game", item.mod_uid, req_uid, False, True
    )
    assert find_widgets(section, RequirementCardRow) == [card]
    assert not card.is_sensitive()
    pending_reload = jobs.pop(0)

    root_win.reset_mock()
    manager.reset_mock()
    opened_urls.clear()

    section.cleanup()
    assert section.is_cleaned_up
    assert card.is_cleaned_up

    stale_jump.emit("clicked")
    stale_link.emit("clicked")
    optional_btn.emit("clicked")
    remove_btn.emit("clicked")
    section.btn_sync.emit("clicked")
    remove_all_btn.emit("clicked")
    _run_queued(pending_reload)

    root_win.select_mod_by_id.assert_not_called()
    manager.set_requirement_override.assert_not_called()
    manager.delete_mod_requirement.assert_not_called()
    manager.delete_mod_requirements.assert_not_called()
    manager.fetch_and_store_mod_requirements.assert_not_called()
    assert opened_urls == []
    assert not find_widgets(section, RequirementCardRow)


def test_mod_details_pane_reclaims_file_tree_and_popovers_across_bind_none_multi_and_teardown(
    monkeypatch,
):
    jobs: list[tuple] = []

    def _queue(task, on_success=None, on_error=None):
        jobs.append((task, on_success, on_error))

    for mod_name in ("pane", "configuration_section", "requirements_section", "staging_watcher"):
        monkeypatch.setattr(f"dunamodmanager.gui.mod_details.{mod_name}.run_in_background", _queue)

    manager = MagicMock()
    manager.get_active_profile.return_value = None
    manager.resolve_staging_recipe.return_value = None
    manager.detect_variant_folders.return_value = []

    pane = ModDetailsPane(manager=manager, is_popup=True)
    item_a = _make_item("00000000-0000-4000-8000-000000000401", "Archive Alpha")
    item_b = _make_item("00000000-0000-4000-8000-000000000402", "Archive Beta")
    paths_a = [f"alpha/group_{i // 15:02d}/sub_{i % 3:02d}/f_{i:03d}.txt" for i in range(150)]
    paths_b = [f"beta/group_{i // 15:02d}/sub_{i % 3:02d}/f_{i:03d}.txt" for i in range(150)]

    # 1. Materialize 150-file tree and requirement card on item_a, then bind_item(None).
    pane.current_item = item_a
    pane.view_stack.set_visible_child_name("files")
    pane._render_file_tree(item_a, paths_a, True)
    pane.reqs_section.populate_requirements(
        ([{"req_mod_uid": "req-a", "req_mod_name": "Req A", "status": "missing"}], []),
        item_a,
        "test_game",
        True,
    )
    fw_a_ref = weakref.ref(pane._file_widget)
    (row_a,) = find_widgets(pane.reqs_section, RequirementCardRow)
    assert row_a.btn_more is not None
    row_a.btn_more.emit("clicked")
    shared_pop_ref = weakref.ref(pane.reqs_section._quick_actions_popover)
    row_a_ref = weakref.ref(row_a)
    del row_a

    pane.bind_item(None)
    reclaim_weakrefs(fw_a_ref, row_a_ref)
    assert fw_a_ref() is None
    assert row_a_ref() is None
    assert shared_pop_ref() is pane.reqs_section._quick_actions_popover

    # 2. Materialize 150-file lazy tree + requirement row on item_b, then switch to multi-select.
    pane.current_item = item_b
    pane.view_stack.set_visible_child_name("files")
    pane._render_file_tree(item_b, paths_b, True)
    more_btn_b = _find_more_button(pane._file_widget)
    assert more_btn_b is not None
    more_btn_b.emit("clicked")
    fw_b_ref = weakref.ref(pane._file_widget)
    pane.reqs_section.populate_requirements(
        ([{"req_mod_uid": "req-b", "req_mod_name": "Req B", "status": "missing"}], []),
        item_b,
        "test_game",
        True,
    )
    (row_b,) = find_widgets(pane.reqs_section, RequirementCardRow)
    assert row_b.btn_more is not None
    row_b.btn_more.emit("clicked")
    assert pane.reqs_section._quick_actions_popover is shared_pop_ref()
    row_b_ref = weakref.ref(row_b)
    del more_btn_b, row_b

    pane.bind_item(None, count=2, selected_mods=[item_a, item_b])
    reclaim_weakrefs(fw_b_ref, row_b_ref)
    assert fw_b_ref() is None
    assert row_b_ref() is None

    # 3. Teardown cleans up pane + shared popover and blocks stale queued batch-calc callbacks.
    stale_batch_job = jobs.pop()
    jobs.clear()
    pane_ref = weakref.ref(pane)
    pane.cleanup()
    pane.cleanup()
    _run_queued(stale_batch_job)
    assert pane.current_item is None
    del stale_batch_job, pane
    reclaim_weakrefs(pane_ref, shared_pop_ref)
    assert pane_ref() is None
    assert shared_pop_ref() is None
