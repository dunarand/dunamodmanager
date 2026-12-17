"""Tests for UI components, graph zombie pruning, singletons, and mod focus."""

from unittest.mock import MagicMock, patch

import gi
import pytest

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gtk, Pango  # type: ignore  # noqa: E402

from dunamodmanager.core.db import DatabaseManager  # noqa: E402
from dunamodmanager.core.manager import ModManager  # noqa: E402
from dunamodmanager.gui.components import (  # noqa: E402
    MetricCard,
    SearchPicker,
    SearchPickerDialog,
    StatusPill,
    TagChip,
)
from dunamodmanager.gui.help_window import HelpWindow  # noqa: E402
from dunamodmanager.gui.main_window import MainWindow, ModItem  # noqa: E402
from dunamodmanager.gui.mod_details import ModPropertiesWindow  # noqa: E402
from dunamodmanager.gui.preferences import PreferencesWindow  # noqa: E402


def test_status_pill_states():
    """Verify StatusPill renders status strings, custom labels, and counts."""
    pill = StatusPill(status="Enabled")
    assert pill.get_status() == "Enabled"
    assert "Enabled" in pill.label.get_text()

    pill.set_status("Missing", count=3)
    assert pill.get_status() == "Missing"
    assert "Missing (3)" in pill.label.get_text()

    pill.set_status("Disabled")
    assert pill.get_status() == "Disabled"
    assert "Disabled" in pill.label.get_text()


def test_status_pill_localizes_mod_status_enum_and_tooltip(monkeypatch):
    """Verify StatusPill localizes ModStatus enum values and tooltips without raw enum repr."""
    from dunamodmanager.core.models.enums import ModStatus

    pill = StatusPill(status=ModStatus.DISABLED, count=2)
    assert pill.get_status() == "Disabled"
    assert "ModStatus" not in pill.label.get_text()
    assert pill.label.get_text() == "Disabled (2)"
    assert "ModStatus" not in (pill.get_tooltip_text() or "")

    def translate_for_test(key, **kwargs):
        return f"Estado: {kwargs['status']}" if key == "ui.common.status_tooltip" else f"[{key}]"

    monkeypatch.setattr("dunamodmanager.gui.components.status_pill.t", translate_for_test)
    monkeypatch.setattr("dunamodmanager.gui.utils.mod_display.translate", translate_for_test)
    for member in ModStatus:
        pill.set_status(member)
        assert pill.get_status() == member.value
        assert "ModStatus." not in pill.label.get_text()
        assert pill.label.get_text().startswith("[ui.common.mod_status.")
        assert pill.get_tooltip_text() == f"Estado: {pill.label.get_text()}"


def test_tag_chip_removable_and_callbacks():
    """Verify TagChip triggers callbacks when clicked or removed."""
    clicked = []
    removed = []

    chip = TagChip(
        tag_name="Gameplay",
        removable=True,
        on_clicked=lambda t: clicked.append(t),
        on_removed=lambda t: removed.append(t),
        on_tag_context_menu=lambda t: None,
    )

    assert chip.tag_name == "Gameplay"
    chip._on_chip_clicked(None, 1, 0, 0)
    assert clicked == ["Gameplay"]

    chip._on_remove_clicked(None)
    assert removed == ["Gameplay"]


def test_tag_chip_keyboard_focus_and_activation():
    """Verify interactive TagChip is keyboard-focusable/activatable while display-only is not."""
    from gi.repository import Gdk

    clicked = []
    chip = TagChip(tag_name="Gameplay", is_clickable=True, on_clicked=lambda t: clicked.append(t))
    assert chip.get_focusable() is True
    assert chip.get_accessible_role() == Gtk.AccessibleRole.BUTTON
    assert chip._on_chip_key_pressed(None, Gdk.KEY_Return, 0, Gdk.ModifierType(0)) is True
    assert chip._on_chip_key_pressed(None, Gdk.KEY_space, 0, Gdk.ModifierType(0)) is True
    assert clicked == ["Gameplay", "Gameplay"]

    static_chip = TagChip(tag_name="Static")
    assert static_chip.get_focusable() is False


def test_log_pagination_bar_accessible_labels():
    """Verify LogPaginationBar buttons and page entry expose AT-SPI accessible labels."""
    import os
    import subprocess
    import sys

    if os.environ.get("GTK_A11Y") == "test":
        from dunamodmanager.gui.components.logging.pagination import LogPaginationBar

        Adw.init()
        bar = LogPaginationBar(on_page_changed=lambda _p: None)
        assert Gtk.test_accessible_has_property(bar.btn_first, Gtk.AccessibleProperty.LABEL)
        assert Gtk.test_accessible_has_property(bar.btn_prev, Gtk.AccessibleProperty.LABEL)
        assert Gtk.test_accessible_has_property(bar.entry_page, Gtk.AccessibleProperty.LABEL)
        assert Gtk.test_accessible_has_relation(bar.entry_page, Gtk.AccessibleRelation.LABELLED_BY)
        assert Gtk.test_accessible_has_property(bar.btn_next, Gtk.AccessibleProperty.LABEL)
        assert Gtk.test_accessible_has_property(bar.btn_last, Gtk.AccessibleProperty.LABEL)
        return

    script = """
import gi
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gtk
from dunamodmanager.gui.components.logging.pagination import LogPaginationBar

Adw.init()
bar = LogPaginationBar(on_page_changed=lambda _p: None)
assert Gtk.test_accessible_has_property(bar.btn_first, Gtk.AccessibleProperty.LABEL)
assert Gtk.test_accessible_has_property(bar.btn_prev, Gtk.AccessibleProperty.LABEL)
assert Gtk.test_accessible_has_property(bar.entry_page, Gtk.AccessibleProperty.LABEL)
assert Gtk.test_accessible_has_relation(bar.entry_page, Gtk.AccessibleRelation.LABELLED_BY)
assert Gtk.test_accessible_has_property(bar.btn_next, Gtk.AccessibleProperty.LABEL)
assert Gtk.test_accessible_has_property(bar.btn_last, Gtk.AccessibleProperty.LABEL)
"""
    env = os.environ.copy()
    env["GTK_A11Y"] = "test"
    res = subprocess.run(
        [sys.executable, "-c", script], env=env, capture_output=True, text=True, timeout=15
    )
    assert res.returncode == 0, res.stderr


def test_metric_card_value_updates():
    """Verify MetricCard renders title, numerical value, and updates."""
    card = MetricCard(title="Active Mods", value=42, subtitle="Deployed")
    assert card.value_label.get_text() == "42"
    assert card.subtitle_label.get_text() == "Deployed"

    card.set_value(50)
    assert card.value_label.get_text() == "50"


def test_search_picker_filtering_and_selection():
    """Verify SearchPicker filters items and triggers selection callback."""
    items = [
        {
            "id": "27f9c579-86a8-52e2-a419-b6a1dde2e6f8",
            "title": "Framework Utility",
            "status": "Enabled",
        },
        {"id": "2", "title": "Archive Extender", "status": "Disabled"},
        {"id": "3", "title": "Tweak Pack", "status": "Downloaded"},
    ]
    selected = []
    picker = SearchPicker(
        items=items,
        on_item_selected=lambda it: selected.append(it),
    )

    # Search for 'extender'
    picker.search_entry.set_text("extender")
    picker.search_entry.emit("search-changed")
    assert picker.scrolled.get_visible() is True

    first_row = picker.suggestions_list.get_first_child()
    assert first_row is not None
    picker.suggestions_list.emit("row-activated", first_row)
    assert len(selected) == 1
    assert selected[0]["title"] == "Archive Extender"

    picker.clear()
    assert picker.search_entry.get_text() == ""
    assert picker.scrolled.get_visible() is False


def test_search_picker_dialog():
    """Verify SearchPickerDialog instantiates without error and invokes on_selected callback."""
    from tests.async_helpers import wait_until

    parent = Gtk.Window()
    items = [{"id": "27f9c579-86a8-52e2-a419-b6a1dde2e6f8", "title": "Test Script Extender"}]
    selected = []
    dialog = SearchPickerDialog(
        parent=parent,
        title="Test Picker",
        items=items,
        on_selected=lambda it: selected.append(it),
    )
    assert dialog.btn_select.get_sensitive() is False
    dialog.picker.search_entry.set_text("Extender")
    wait_until(lambda: dialog.picker.scrolled.get_visible())
    searches = []
    dialog.picker.search_entry.connect(
        "search-changed", lambda entry: searches.append(entry.get_text())
    )
    dialog.picker.suggestions_list.emit(
        "row-activated", dialog.picker.suggestions_list.get_row_at_index(0)
    )
    wait_until(lambda: items[0]["title"] in searches)
    assert not dialog.picker.scrolled.get_visible()
    assert dialog.selected_item == items[0]
    assert dialog.btn_select.get_sensitive() is True

    # Trigger click
    dialog._on_select_clicked(dialog.btn_select)
    assert len(selected) == 1
    assert selected[0]["id"] == "27f9c579-86a8-52e2-a419-b6a1dde2e6f8"
    dialog.destroy()
    parent.destroy()


def test_search_picker_markup_safety_and_escape_clears_first():
    """Escape picker markup and clear active search before closing the dialog."""
    items = [
        {"id": "1", "title": "Core & <Utils>", "status": "Enabled"},
    ]
    picker = SearchPicker(
        title="Tools & <Utilities>",
        description="Search & <Select>",
        items=items,
    )
    from tests.async_helpers import widget_markup_label

    _, _, parsed_title, _ = Pango.parse_markup(widget_markup_label(picker, "title"), -1, "\0")
    _, _, parsed_desc, _ = Pango.parse_markup(widget_markup_label(picker, "description"), -1, "\0")
    assert parsed_title == "Tools & <Utilities>"
    assert parsed_desc == "Search & <Select>"

    parent = Gtk.Window()
    dialog = SearchPickerDialog(parent=parent, title="Pick & <Choose>", items=items)
    try:
        dialog.picker.search_entry.set_text("Core")
        dialog.picker.search_entry.emit("search-changed")
        assert dialog.picker.scrolled.get_visible() is True
        result = dialog.picker.suggestions_list.get_row_at_index(0)
        assert result.get_title() == items[0]["title"]

        # First Escape via dialog key controller clears active search without closing
        with patch.object(dialog, "close") as mock_close:
            controllers = dialog.observe_controllers()
            handled = False
            for idx in range(controllers.get_n_items()):
                ctrl = controllers.get_item(idx)
                if isinstance(ctrl, Gtk.EventControllerKey):
                    if ctrl.emit("key-pressed", Gdk.KEY_Escape, 0, Gdk.ModifierType(0)):
                        handled = True
                        break
            assert handled is True
            mock_close.assert_not_called()
            assert dialog.picker.search_entry.get_text() == ""
            assert dialog.picker.scrolled.get_visible() is False

            # Also verify stop-search from focused SearchEntry clears search before closing
            dialog.picker.search_entry.set_text("Core")
            dialog.picker.search_entry.emit("stop-search")
            mock_close.assert_not_called()
            assert dialog.picker.search_entry.get_text() == ""

            # Second Escape when search text is empty closes the dialog
            dialog.picker.search_entry.emit("stop-search")
            mock_close.assert_called_once()
    finally:
        dialog.destroy()
        parent.destroy()


def test_graph_zombie_nodes_pruning(tmp_path):
    """Ensure replaced/aliased raw targets and uninstalled nodes are pruned from graph payload."""
    db_file = tmp_path / "graph_zombies.sqlite"
    db = DatabaseManager(db_file)
    manager = None
    try:
        from tests.gui.identity_data import seed_parents

        seed_parents(
            db,
            [
                "08a14791-9e48-57c1-98f4-efb2b6df2c25",
                "27f9c579-86a8-52e2-a419-b6a1dde2e6f8",
                "69ef0155-d7ae-5917-91a6-5575e802eac4",
                "7de77ab8-a9ad-530a-a2d0-6818cd9293c6",
                "999ffa3d-a076-544c-9cbb-8636320d0c9e",
                "b8a541e1-db4b-5ecf-8f84-356918c4c6c3",
                "c1eadddb-e1c2-5adf-9f58-198d45560e11",
                "e85f46ad-2490-538b-844a-e8aa2e22df0c",
            ],
        )
        manager = ModManager(db=db)

        with patch.object(manager, "get_local_mods") as mock_get_local:
            # Local mods installed: Mod 100 and Mod 300 (Replacement)
            mock_get_local.return_value = [
                {
                    "mod_uid": "c1eadddb-e1c2-5adf-9f58-198d45560e11",
                    "title": "Mod 100",
                    "status": "Enabled",
                },
                {
                    "mod_uid": "999ffa3d-a076-544c-9cbb-8636320d0c9e",
                    "title": "Mod 300 Replacement",
                    "status": "Enabled",
                },
            ]

            # Requirement: Mod 100 requires Mod 200 (Legacy). But 200 is aliased globally to 300.
            db.save_mod_requirements(
                "test_game",
                "c1eadddb-e1c2-5adf-9f58-198d45560e11",
                [
                    {
                        "req_mod_uid": "69ef0155-d7ae-5917-91a6-5575e802eac4",
                        "req_mod_name": "Legacy Mod 200",
                        "notes": "",
                        "url": "",
                        "is_external": False,
                    }
                ],
                [],
            )
            db.set_dependency_alias(
                "test_game",
                source_mod_uid="69ef0155-d7ae-5917-91a6-5575e802eac4",
                target_mod_uid="999ffa3d-a076-544c-9cbb-8636320d0c9e",
                target_mod_name="Mod 300 Replacement",
                is_global=True,
            )

            graph = manager.get_library_dependency_graph("Test Game")
            node_ids = {n["id"] for n in graph["nodes"]}

            # The replaced target must not remain as a zombie node.
            assert "c1eadddb-e1c2-5adf-9f58-198d45560e11" in node_ids
            assert "999ffa3d-a076-544c-9cbb-8636320d0c9e" in node_ids
            assert "69ef0155-d7ae-5917-91a6-5575e802eac4" not in node_ids

            # Edge should point directly from 100 to 300
            assert len(graph["edges"]) == 1
            assert graph["edges"][0]["source"] == "c1eadddb-e1c2-5adf-9f58-198d45560e11"
            assert graph["edges"][0]["target"] == "999ffa3d-a076-544c-9cbb-8636320d0c9e"
            assert graph["edges"][0]["is_aliased"] is True
    finally:
        if manager is not None:
            manager.close()
        db.close()


def test_singleton_window_management():
    """Verify PreferencesWindow, HelpWindow, and ModPropertiesWindow enforce singletons."""
    # Test PreferencesWindow
    pref1 = PreferencesWindow.open()
    pref2 = PreferencesWindow.open()
    assert pref1 is pref2
    pref1.close()
    pref1._on_preferences_close(pref1)
    assert PreferencesWindow._instance is None

    # Test HelpWindow
    help1 = HelpWindow.open()
    help2 = HelpWindow.open()
    assert help1 is help2
    help1.close()
    help1._on_help_close(help1)
    assert HelpWindow._instance is None

    # Test ModPropertiesWindow
    item1 = ModItem(
        mod_uid="08a14791-9e48-57c1-98f4-efb2b6df2c25",
        source="nexus",
        provider_mod_id="101",
        title="Mod One",
    )
    item2 = ModItem(
        mod_uid="7de77ab8-a9ad-530a-a2d0-6818cd9293c6",
        source="nexus",
        provider_mod_id="102",
        title="Mod Two",
    )
    prop1 = ModPropertiesWindow.open(item1)
    prop2 = ModPropertiesWindow.open(item2)
    assert prop1 is prop2
    assert prop1.item.mod_uid == "7de77ab8-a9ad-530a-a2d0-6818cd9293c6"
    assert "Mod Two" in prop1.get_title()
    prop1.close()
    prop1._on_properties_close(prop1)
    assert ModPropertiesWindow._instance is None


def test_mod_focus_dynamic_filter_clearing():
    """Verify focusing a mod while hidden by active sidebar filters dynamically resets filters."""
    mock_manager = MagicMock()
    mock_manager.get_known_games.return_value = ["Test Game"]

    with patch("dunamodmanager.gui.main_window.ModManager", return_value=mock_manager):
        win = MainWindow()
        item1 = ModItem(
            mod_uid="e85f46ad-2490-538b-844a-e8aa2e22df0c",
            source="nexus",
            provider_mod_id="10",
            title="Vehicle Mod",
            categories="Vehicles",
        )
        item2 = ModItem(
            mod_uid="b8a541e1-db4b-5ecf-8f84-356918c4c6c3",
            source="nexus",
            provider_mod_id="20",
            title="Clothing Mod",
            categories="Clothing",
        )
        win.list_store.append(item1)
        win.list_store.append(item2)
        win._rebuild_mod_indices()

        # Activate filter for Vehicles only
        win.filter_panel.active_category_filters = {"Vehicles"}
        win.filter.changed(Gtk.FilterChange.DIFFERENT)

        # Mod 20 should be hidden by filter
        assert win.filter_mod_func(item2) is False

        # Switch/focus on Mod 20
        with patch.object(win, "show_toast") as mock_toast:
            win.switch_to_mods_list("Test Game", "b8a541e1-db4b-5ecf-8f84-356918c4c6c3")

            # Filters should have been dynamically reset
            assert len(win.filter_panel.active_category_filters) == 0
            mock_toast.assert_called_with("Cleared filters to reveal mod")


def test_async_dependency_check_flow():
    """Verify _check_dependencies_and_proceed runs async and proceeds if no issues."""
    mock_manager = MagicMock()
    mock_manager.get_local_mods.return_value = [
        {"mod_uid": "27f9c579-86a8-52e2-a419-b6a1dde2e6f8", "title": "Mod 1"}
    ]
    mock_manager.get_dependency_status.return_value = []

    with (
        patch("dunamodmanager.gui.main_window.ModManager", return_value=mock_manager),
        patch("dunamodmanager.gui.utils.async_helpers.run_in_background") as mock_bg,
    ):
        win = MainWindow()
        item = ModItem(
            mod_uid="27f9c579-86a8-52e2-a419-b6a1dde2e6f8",
            source="nexus",
            provider_mod_id="1",
            title="Mod 1",
        )
        proceed_called = []

        win._check_dependencies_and_proceed(
            "Test Game",
            [item],
            lambda: proceed_called.append(True),
        )

        assert mock_bg.called
        # Execute the task and success callbacks directly
        task_fn, success_fn, error_fn = mock_bg.call_args[0][:3]
        issues = task_fn()
        assert issues == []

        success_fn(issues)
        assert len(proceed_called) == 1


def test_debounce_timer_start_and_debounce():
    from dunamodmanager.gui.utils.async_helpers import DebounceTimer
    from tests.async_helpers import wait_until

    called = []
    timer = DebounceTimer(10)
    timer.debounce(lambda: called.append("first"))
    timer.debounce(lambda: called.append("second"))
    wait_until(lambda: called == ["second"])

    timer.debounce(lambda: called.append("cancelled"))
    timer.cancel()
    assert timer._source_id is None
    from gi.repository import GLib

    elapsed = []
    GLib.timeout_add(30, lambda: elapsed.append(True) or GLib.SOURCE_REMOVE)
    wait_until(lambda: bool(elapsed))
    assert called == ["second"]


def test_adaptive_debounce_timer_isolated_and_burst(monkeypatch):
    from dunamodmanager.gui.utils import async_helpers as async_mod
    from dunamodmanager.gui.utils.async_helpers import AdaptiveDebounceTimer

    clock = [100.0]
    monkeypatch.setattr(async_mod.time, "monotonic", lambda: clock[0])

    called = []
    timer = AdaptiveDebounceTimer(delay_ms=40, burst_threshold_ms=100, burst_streak_limit=3)

    # Isolated call (streak 1 < 3) uses idle_add (runs immediately on next tick)
    timer.debounce(lambda: called.append("call-1"))
    assert timer.is_active
    assert timer.source_id != 0

    from tests.async_helpers import wait_until

    wait_until(lambda: "call-1" in called)
    assert "call-1" in called
    assert not timer.is_active

    # Rapid calls in succession within burst_threshold_ms reaching streak limit 3
    clock[0] += 0.02
    timer.debounce(lambda: called.append("burst-1"))
    assert timer._streak_count == 2
    clock[0] += 0.02
    timer.debounce(lambda: called.append("burst-2"))
    assert timer._streak_count == 3  # reaches limit, throttles with timeout_add

    # Cancel & reset
    timer.reset()
    assert not timer.is_active
    assert timer._streak_count == 0


def test_mod_details_pane_with_manager():
    from dunamodmanager.core.i18n import translate
    from dunamodmanager.gui.mod_details import ModDetailsPane
    from dunamodmanager.gui.models import ModItem

    mgr = ModManager()
    pane = ModDetailsPane(manager=mgr, is_popup=True)
    try:
        item = ModItem(mod_uid="27f9c579-86a8-52e2-a419-b6a1dde2e6f8", title="Sample Mod")
        pane.bind_item(item)
        assert pane.title_label.get_text() == "Sample Mod"
        pane.bind_item(None)
        assert pane.title_label.get_text() == translate("ui.mod_details.empty_title")
    finally:
        pane.cleanup()
        mgr.close()


pytestmark = pytest.mark.usefixtures("test_plugin")
