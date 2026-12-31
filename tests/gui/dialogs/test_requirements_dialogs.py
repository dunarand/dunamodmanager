from unittest.mock import MagicMock

import pytest

from dunamodmanager.core.i18n import translate
from dunamodmanager.core.manager import ModManager
from dunamodmanager.core.parser import get_game_domain
from tests.async_helpers import find_widgets, run_in_background_sync, wait_until


def _requirements_header(section):
    from gi.repository import Adw

    (header,) = [
        row
        for row in find_widgets(section, Adw.ActionRow)
        if row.get_title() == translate("ui.mod_details.requirements_header")
    ]
    return header


def _button_with_tooltip(widget, key):
    from gi.repository import Gtk

    (button,) = [
        button
        for button in find_widgets(widget, Gtk.Button)
        if button.get_tooltip_text() == translate(key)
    ]
    return button


@pytest.fixture
def temp_db(isolated_db):
    from tests.gui.identity_data import seed_parents

    seed_parents(
        isolated_db,
        [
            "69ef0155-d7ae-5917-91a6-5575e802eac4",
            "999ffa3d-a076-544c-9cbb-8636320d0c9e",
            "9a653256-f6c6-5c63-9647-72b7099158b5",
            "c1eadddb-e1c2-5adf-9f58-198d45560e11",
            "c24de3fe-5d4f-5ad1-9433-7f5b6cfecd4c",
            "e85f46ad-2490-538b-844a-e8aa2e22df0c",
        ],
    )
    seed_parents(isolated_db, ["f3cead8f-b9a7-45dd-8704-24cf2ea5603c"])
    return isolated_db


def test_dependency_analyzer_pane_rows_and_actions(temp_db, monkeypatch):
    """Test DependencyAnalyzerPane row creation, alias removal, and optional marking."""
    import gi

    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")
    from gi.repository import Adw, Gtk  # type: ignore[attr-defined]

    Adw.init()

    from dunamodmanager.gui.views.dependency_analyzer_pane import DependencyAnalyzerPane

    manager = ModManager(db=temp_db)
    game = "test_game"
    parent_uid = "e85f46ad-2490-538b-844a-e8aa2e22df0c"
    missing_uid = "69ef0155-d7ae-5917-91a6-5575e802eac4"
    temp_db.save_mod_requirements(
        game, parent_uid, [{"req_mod_uid": missing_uid, "req_mod_name": "Missing Lib"}], []
    )
    manager.set_dependency_alias(
        game,
        "999ffa3d-a076-544c-9cbb-8636320d0c9e",
        "f3cead8f-b9a7-45dd-8704-24cf2ea5603c",
        is_global=False,
        scoped_mod_uid=parent_uid,
    )

    def overview(requested_game):
        (requirement,) = temp_db.get_mod_requirements(requested_game, parent_uid)
        return {
            "items": [
                {
                    "req_mod_uid": "c1eadddb-e1c2-5adf-9f58-198d45560e11",
                    "req_mod_name": "Downloaded Lib",
                    "is_downloaded": True,
                    "required_by": [{"mod_uid": parent_uid, "title": "Active Mod"}],
                },
                {**requirement, "notes": "Requires v2+"},
            ],
            "aliases": manager.get_dependency_aliases(requested_game),
        }

    monkeypatch.setattr(manager, "find_dependencies_overview", overview)
    monkeypatch.setattr(
        "dunamodmanager.gui.views.dependency_analyzer_pane.run_in_background",
        run_in_background_sync,
    )
    pane = DependencyAnalyzerPane(window=MagicMock(current_game=game), manager=manager)
    window = Gtk.Window(child=pane, default_width=1000, default_height=800)

    def rendered_row(title):
        return next(
            (
                row
                for row in find_widgets(pane, Adw.ActionRow)
                if row.get_mapped() and title in row.get_title()
            ),
            None,
        )

    try:
        Gtk.Widget.set_visible(window, True)
        pane.refresh_data()
        assert not pane.group_overrides.is_expanded

        pane.set_filter("downloaded")
        wait_until(lambda: rendered_row("Downloaded Lib") is not None)
        assert "Active Mod" in rendered_row("Downloaded Lib").get_subtitle()

        pane.set_filter("required")
        wait_until(lambda: rendered_row("Missing Lib") is not None)
        missing_row = rendered_row("Missing Lib")
        assert "Requires v2+" in missing_row.get_subtitle()
        _button_with_tooltip(missing_row, "ui.dependency_analyzer.row.optional_tooltip").emit(
            "clicked"
        )
        (requirement,) = temp_db.get_mod_requirements(game, parent_uid)
        assert requirement["is_optional"] is True

        pane.set_filter("optional")
        wait_until(lambda: rendered_row("Missing Lib") is not None)
        assert "Requires v2+" in rendered_row("Missing Lib").get_subtitle()

        pane.set_filter("overrides")
        alias_uid = "f3cead8f-b9a7-45dd-8704-24cf2ea5603c"
        wait_until(lambda: rendered_row(alias_uid) is not None)
        alias_row = rendered_row(alias_uid)
        _button_with_tooltip(alias_row, "ui.dependency_analyzer.row.remove_override_tooltip").emit(
            "clicked"
        )
        assert manager.get_dependency_aliases(game) == []
        wait_until(lambda: rendered_row(alias_uid) is None)
    finally:
        pane._on_destroy()
        window.destroy()
        manager.close()


def test_mod_details_pane_requirements_button_states(temp_db, monkeypatch):
    """Test requirement status, quick actions, and removal through the details pane."""
    from gi.repository import Gtk

    from dunamodmanager.core.config import config
    from dunamodmanager.gui.components.search_picker import SearchPickerDialog
    from dunamodmanager.gui.mod_details import ModDetailsPane
    from dunamodmanager.gui.mod_details.requirements_section import RequirementCardRow
    from dunamodmanager.gui.models import ModItem

    monkeypatch.setattr(
        "dunamodmanager.gui.mod_details.requirements_section.run_in_background",
        lambda task, on_success=None, on_error=None, *a, **kw: (
            on_success(task(*a, **kw)) if on_success else task(*a, **kw)
        ),
    )

    manager = ModManager(db=temp_db)
    try:
        game_domain = get_game_domain("test_game")
        config.active_game_id = game_domain
        pane = ModDetailsPane(manager=manager, is_popup=True)
        window = Gtk.Window(child=pane)
        Gtk.Widget.set_visible(window, True)
        section = pane.reqs_section
        header = _requirements_header(section)
        add = _button_with_tooltip(header, "ui.mod_details.add_custom_requirement")
        remove = _button_with_tooltip(section, "ui.mod_details.remove_requirements")

        def quick_action(key):
            (card,) = find_widgets(section, RequirementCardRow)
            assert card.btn_more is not None
            card.btn_more.emit("clicked")
            popover = section._quick_actions_popover
            assert popover is not None
            (button,) = [
                button
                for button in find_widgets(popover, Gtk.Button)
                if button.get_label() == translate(key)
            ]
            return button

        def check_picker(button, title):
            opened = []
            present = SearchPickerDialog.present

            def capture(picker, parent=None):
                present(picker, parent)
                opened.append(picker)

            monkeypatch.setattr(SearchPickerDialog, "present", capture)
            button.emit("clicked")
            monkeypatch.setattr(SearchPickerDialog, "present", present)
            (dialog,) = opened
            try:
                assert dialog.get_title() == title
            finally:
                dialog.destroy()

        try:
            item = ModItem(
                mod_uid="9a653256-f6c6-5c63-9647-72b7099158b5",
                source="nexus",
                provider_mod_id="2001",
                title="Test Mod",
            )

            # 1. Unsynced state
            pane.bind_item(item)
            pane.view_stack.set_visible_child_name("reqs")
            assert header.get_subtitle() == translate("ui.mod_details.status_not_fetched")
            assert add.get_sensitive()
            assert section.btn_sync.get_sensitive()
            assert not remove.get_sensitive()

            # 2. Synced with 0 requirements
            temp_db.save_mod_requirements(
                game_domain, "9a653256-f6c6-5c63-9647-72b7099158b5", [], []
            )
            item.invalidate_requirements_cache()
            pane.bind_item(item, force_rebuild=True)
            assert header.get_subtitle() == translate("ui.mod_details.status_no_reqs")
            assert not section.btn_sync.get_sensitive()
            assert remove.get_sensitive()

            # 3. Synced requirements display the stored name and notes.
            temp_db.save_mod_requirements(
                game_domain,
                "9a653256-f6c6-5c63-9647-72b7099158b5",
                [
                    {
                        "req_mod_uid": "c24de3fe-5d4f-5ad1-9433-7f5b6cfecd4c",
                        "req_mod_name": "Base Lib",
                        "notes": "v1.2+",
                    }
                ],
                [],
            )
            item.invalidate_requirements_cache()
            pane.bind_item(item, force_rebuild=True)
            assert header.get_subtitle() == translate("ui.mod_details.reqs_summary", mods=1, dlcs=0)
            assert not section.btn_sync.get_sensitive()
            assert remove.get_sensitive()
            (card,) = find_widgets(section, RequirementCardRow)
            assert card.title_label.get_text() == "Base Lib"
            assert card.subtitle_label.get_text() == "v1.2+"

            quick_action("ui.mod_details.quick_actions.rule_optional").emit("clicked")
            reqs_status = manager.get_dependency_status(
                game_domain, "9a653256-f6c6-5c63-9647-72b7099158b5"
            )
            assert len(reqs_status) == 1
            assert reqs_status[0]["is_optional_override"] is True

            # 4. The quick action and add button open their respective pickers.
            check_picker(
                quick_action("ui.mod_details.quick_actions.fulfill_with"),
                translate("ui.mod_details.properties_window.fulfill_dialog_title", name="Base Lib"),
            )
            check_picker(add, translate("ui.mod_details.add_custom_requirement"))

            # 5. Removal clears the saved requirements and resets the visible actions.
            remove.emit("clicked")
            assert not manager.has_mod_requirements_synced(game_domain, item.mod_uid)
            assert not find_widgets(section, RequirementCardRow)
            assert header.get_subtitle() == translate("ui.mod_details.status_not_fetched")
            assert section.btn_sync.get_sensitive()
            assert not remove.get_sensitive()
        finally:
            pane.cleanup()
            window.destroy()
    finally:
        manager.close()


def test_batch_assign_requirements_switch_accessible_and_rows_clamped():
    """Verify BatchAssignRequirementsDialog sets accessible relations and clamps long titles."""
    import os
    import subprocess
    import sys

    if os.environ.get("GTK_A11Y") == "test":
        from unittest.mock import patch

        import gi

        gi.require_version("Gtk", "4.0")
        gi.require_version("Adw", "1")
        from gi.repository import Adw, Gtk

        from dunamodmanager.gui.batch_requirements_dialog import BatchAssignRequirementsDialog

        Adw.init()
        parent = Gtk.Window()
        dlg = None
        try:
            mgr = MagicMock()
            with patch("dunamodmanager.gui.batch_requirements_dialog.run_in_background"):
                dlg = BatchAssignRequirementsDialog(
                    parent=parent,
                    game_name="test_game",
                    target_mods=[{"mod_uid": "u1", "title": "Target Mod"}],
                    manager=mgr,
                )
            dlg.selected_cand = {
                "mod_uid": "u2",
                "provider_mod_id": "42",
                "title": "Very Long Prerequisite & Framework Utility " * 4,
            }
            dlg._on_stage_clicked(dlg.add_btn)
            assert len(dlg._staged_row_widgets) == 1
            row = dlg._staged_row_widgets[0]
            assert row.get_title_lines() == 1
            assert row.get_subtitle_lines() == 1

            switches = find_widgets(row, Gtk.Switch)
            buttons = find_widgets(row, Gtk.Button)
            assert len(switches) == 1
            assert Gtk.test_accessible_has_property(switches[0], Gtk.AccessibleProperty.LABEL)
            assert Gtk.test_accessible_has_relation(switches[0], Gtk.AccessibleRelation.LABELLED_BY)
            del_btn = next(b for b in buttons if b.has_css_class("destructive-action"))
            assert Gtk.test_accessible_has_property(del_btn, Gtk.AccessibleProperty.LABEL)
            switches[0].set_active(True)
            assert dlg._staged_requirements[0]["is_optional"] is True
        finally:
            if dlg is not None:
                dlg.destroy()
            parent.destroy()
        return

    script = """
import gi
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from unittest.mock import MagicMock, patch
from gi.repository import Adw, Gtk
from dunamodmanager.gui.batch_requirements_dialog import BatchAssignRequirementsDialog
from tests.async_helpers import find_widgets

Adw.init()
parent = Gtk.Window()
mgr = MagicMock()
with patch("dunamodmanager.gui.batch_requirements_dialog.run_in_background"):
    dlg = BatchAssignRequirementsDialog(
        parent=parent,
        game_name="test_game",
        target_mods=[{"mod_uid": "u1", "title": "Target Mod"}],
        manager=mgr,
    )
dlg.selected_cand = {
    "mod_uid": "u2",
    "provider_mod_id": "42",
    "title": "Very Long Prerequisite & Framework Utility " * 4,
}
dlg._on_stage_clicked(dlg.add_btn)
assert len(dlg._staged_row_widgets) == 1
row = dlg._staged_row_widgets[0]
assert row.get_title_lines() == 1
assert row.get_subtitle_lines() == 1

switches = find_widgets(row, Gtk.Switch)
buttons = find_widgets(row, Gtk.Button)
assert len(switches) == 1
assert Gtk.test_accessible_has_property(switches[0], Gtk.AccessibleProperty.LABEL)
assert Gtk.test_accessible_has_relation(switches[0], Gtk.AccessibleRelation.LABELLED_BY)
del_btn = next(b for b in buttons if b.has_css_class("destructive-action"))
assert Gtk.test_accessible_has_property(del_btn, Gtk.AccessibleProperty.LABEL)
switches[0].set_active(True)
assert dlg._staged_requirements[0]["is_optional"] is True
dlg.destroy()
parent.destroy()
"""
    env = os.environ.copy()
    env["GTK_A11Y"] = "test"
    res = subprocess.run(
        [sys.executable, "-c", script], env=env, capture_output=True, text=True, timeout=15
    )
    assert res.returncode == 0, res.stderr


def test_requirements_sync_propagates_error_and_enable_uses_canonical_id(monkeypatch):
    """Sync failures invoke on_error with toast/reset, and Enable passes canonical mod/group ID."""
    from dunamodmanager.core.i18n import translate
    from dunamodmanager.gui.mod_details import requirements_section as req_mod
    from dunamodmanager.gui.models import ModItem

    def dispatch(task, on_success=None, on_error=None):
        try:
            result = task()
        except Exception as error:
            if on_error is not None:
                on_error(error)
        else:
            if on_success is not None:
                on_success(result)

    monkeypatch.setattr(req_mod, "run_in_background", dispatch)

    manager = MagicMock()
    manager.has_mod_requirements_synced.return_value = False
    manager.get_dependency_status.return_value = []
    manager.get_mod_dlc_requirements.return_value = []
    manager.fetch_and_store_mod_requirements.side_effect = ConnectionError("network timeout")

    root_win = MagicMock()
    root_win._subscriptions_cleaned = False
    item = ModItem(
        mod_uid="9a653256-f6c6-5c63-9647-72b7099158b5",
        source="nexus",
        provider_mod_id="2001",
        title="Parent Mod",
    )
    section = req_mod.ModRequirementsSection(
        manager=manager,
        get_current_item=lambda: item,
        get_root_window=lambda: root_win,
    )
    try:
        section.btn_sync.emit("clicked")
        assert section.btn_sync.get_sensitive() is True
        assert _requirements_header(section).get_subtitle() == translate(
            "ui.mod_details.status_not_fetched"
        )
        root_win.show_toast.assert_called_once_with(
            translate(
                "ui.mod_details.toasts.fetch_requirements_failed",
                title="Parent Mod",
                error="network timeout",
            )
        )

        # Requirement whose upstream name differs from local title still resolves via canonical ID
        req_entry = {
            "req_mod_uid": "c24de3fe-5d4f-5ad1-9433-7f5b6cfecd4c",
            "req_mod_name": "Upstream Title",
            "effective_req_uid": "c24de3fe-5d4f-5ad1-9433-7f5b6cfecd4c",
            "status": "disabled",
        }
        card = section._create_requirement_card(req_entry, item, "test_game")
        assert card.btn_enable is not None
        card.btn_enable.emit("clicked")
        root_win.on_enable_mod.assert_called_once()
        variant = root_win.on_enable_mod.call_args.args[1]
        assert variant.get_string() == "c24de3fe-5d4f-5ad1-9433-7f5b6cfecd4c"

        # Canonical group_id takes precedence when supplied
        req_with_group = dict(
            req_entry,
            group_id="c24de3fe-5d4f-5ad1-9433-7f5b6cfecd4c_Local Renamed Title",
        )
        card2 = section._create_requirement_card(req_with_group, item, "test_game")
        assert card2.btn_enable is not None
        card2.btn_enable.emit("clicked")
        assert (
            root_win.on_enable_mod.call_args.args[1].get_string()
            == "c24de3fe-5d4f-5ad1-9433-7f5b6cfecd4c_Local Renamed Title"
        )
    finally:
        section.cleanup()


def test_batch_assign_requirements_loads_candidates_and_applies(sync_background):
    """Candidate loading populates picker items (excluding targets) and apply commits batch."""
    from types import SimpleNamespace

    from gi.repository import Adw, Gtk

    from dunamodmanager.gui.batch_requirements_dialog import BatchAssignRequirementsDialog

    Adw.init()
    sync_background("dunamodmanager.gui.batch_requirements_dialog.run_in_background")

    manager = MagicMock()
    manager.db.get_installed_mod_summaries.return_value = [
        {
            "mod_uid": "target-uid-1",
            "provider_mod_id": "1",
            "source": "nexus",
            "title": "Target Mod",
            "status": "enabled",
        },
        {
            "mod_uid": "cand-local-1",
            "provider_mod_id": "10",
            "source": "nexus",
            "title": "Local Library",
            "status": "enabled",
        },
    ]
    manager.get_unresolved_external_requirements.return_value = [
        {
            "mod_uid": "cand-ext-1",
            "provider_mod_id": "20",
            "source": "nexus",
            "title": "External Library",
        },
        {
            "mod_uid": "cand-local-1",
            "provider_mod_id": "10",
            "source": "nexus",
            "title": "Duplicate Local",
        },
    ]

    target_mod = SimpleNamespace(
        mod_uid="target-uid-1",
        title="Target Mod",
        invalidate_requirements_cache=MagicMock(),
    )
    on_applied = MagicMock()
    parent = Gtk.Window()
    dlg = None
    try:
        dlg = BatchAssignRequirementsDialog(
            parent=parent,
            game_name="test_game",
            target_mods=[target_mod],
            manager=manager,
            on_applied=on_applied,
        )
        candidate_ids = [item["mod_uid"] for item in dlg.picker_row.items]
        assert candidate_ids == ["cand-local-1", "cand-ext-1"]

        dlg.selected_cand = dlg.picker_row.items[0]
        dlg._on_stage_clicked(dlg.add_btn)
        assert dlg.btn_apply.get_sensitive() is True

        close_calls = 0
        orig_close = dlg.close

        def _spy_close():
            nonlocal close_calls
            close_calls += 1
            orig_close()

        dlg.close = _spy_close
        dlg.btn_apply.emit("clicked")

        manager.add_custom_requirements_batch.assert_called_once_with(
            "test_game",
            ["target-uid-1"],
            "cand-local-1",
            req_mod_name="Local Library",
            is_optional=False,
        )
        target_mod.invalidate_requirements_cache.assert_called_once()
        on_applied.assert_called_once()
        assert close_calls == 1
    finally:
        if dlg is not None:
            dlg.destroy()
        parent.destroy()


def test_batch_assign_requirements_error_reenables_apply_button(sync_background):
    """Apply failures re-enable the Apply button without invoking on_applied or closing."""
    from types import SimpleNamespace

    from gi.repository import Adw, Gtk

    from dunamodmanager.gui.batch_requirements_dialog import BatchAssignRequirementsDialog

    Adw.init()
    sync_background("dunamodmanager.gui.batch_requirements_dialog.run_in_background")

    manager = MagicMock()
    manager.db.get_installed_mod_summaries.return_value = [
        {
            "mod_uid": "cand-1",
            "provider_mod_id": "11",
            "source": "nexus",
            "title": "Sample Lib",
            "status": "installed",
        }
    ]
    manager.get_unresolved_external_requirements.return_value = []
    manager.add_custom_requirements_batch.side_effect = RuntimeError("database is locked")

    target_mod = SimpleNamespace(
        mod_uid="target-1",
        title="Target Mod",
        invalidate_requirements_cache=MagicMock(),
    )
    on_applied = MagicMock()
    parent = Gtk.Window()
    dlg = None
    try:
        dlg = BatchAssignRequirementsDialog(
            parent=parent,
            game_name="test_game",
            target_mods=[target_mod],
            manager=manager,
            on_applied=on_applied,
        )
        dlg.selected_cand = dlg.picker_row.items[0]
        dlg._on_stage_clicked(dlg.add_btn)
        assert dlg.btn_apply.get_sensitive() is True

        dlg.btn_apply.emit("clicked")

        assert dlg.btn_apply.get_sensitive() is True
        assert dlg._closed is False
        target_mod.invalidate_requirements_cache.assert_not_called()
        on_applied.assert_not_called()
    finally:
        if dlg is not None:
            dlg.destroy()
        parent.destroy()


@pytest.mark.parametrize("fail_apply", [False, True])
def test_batch_assign_requirements_late_callbacks_after_destroy_are_ignored(
    queued_background, fail_apply: bool
):
    """Late candidate load and apply callbacks after destroy do not crash or mutate state."""
    from types import SimpleNamespace

    from gi.repository import Adw, Gtk

    from dunamodmanager.gui.batch_requirements_dialog import BatchAssignRequirementsDialog

    Adw.init()
    queue = queued_background("dunamodmanager.gui.batch_requirements_dialog.run_in_background")

    manager = MagicMock()
    manager.db.get_installed_mod_summaries.return_value = [
        {
            "mod_uid": "cand-1",
            "provider_mod_id": "15",
            "source": "nexus",
            "title": "Sample Mod",
            "status": "installed",
        }
    ]
    manager.get_unresolved_external_requirements.return_value = []
    if fail_apply:
        manager.add_custom_requirements_batch.side_effect = RuntimeError("write failed")

    target_mod = SimpleNamespace(
        mod_uid="target-1",
        title="Target Mod",
        invalidate_requirements_cache=MagicMock(),
    )
    on_applied = MagicMock()
    parent = Gtk.Window()
    dlg = BatchAssignRequirementsDialog(
        parent=parent,
        game_name="test_game",
        target_mods=[target_mod],
        manager=manager,
        on_applied=on_applied,
    )
    try:
        # Initial candidate-load job is queued
        assert len(queue) == 1
        dlg.selected_cand = {
            "mod_uid": "cand-1",
            "provider_mod_id": "15",
            "title": "Sample Mod",
        }
        dlg._on_stage_clicked(dlg.add_btn)
        dlg.btn_apply.emit("clicked")
        assert len(queue) == 2

        dlg.emit("close-request")
        assert dlg._closed is True
        dlg.destroy()
        queue.drain()

        assert dlg.picker_row.items == []
        target_mod.invalidate_requirements_cache.assert_not_called()
        on_applied.assert_not_called()
    finally:
        dlg.destroy()
        parent.destroy()
