"""Tests for the Dedicated Dependency Analyzer Page view."""

from unittest.mock import MagicMock, call

import pytest
from gi.repository import GLib, Gtk

from dunamodmanager.gui.library_pane.tools_section import ToolsSection
from dunamodmanager.gui.views.dependency_analyzer_pane import DependencyAnalyzerPane
from tests.async_helpers import run_in_background_sync, wait_until


def section_records(pane, section, *, visible=True):
    model = pane.visible_model if visible else pane.row_model
    return [
        record for record in model if record.spec is not None and record.spec.section == section
    ]


def section_titles(pane, section):
    return {record.spec.factory().get_title() for record in section_records(pane, section)}


def action_row(pane, section, index=0):
    return section_records(pane, section)[index].spec.factory()


def test_optional_search_caps_matches_and_can_find_the_last_dependency():
    pane = DependencyAnalyzerPane(window=MagicMock(current_game="test_game"), manager=MagicMock())
    pane._data = {
        "items": [
            {
                "req_mod_uid": f"test_dependency_{i}",
                "req_mod_name": f"Optional Dependency {i:02d}",
                "is_optional": True,
            }
            for i in range(60)
        ]
    }
    try:
        pane._render_items()
        assert len(section_records(pane, "optional")) == 25
        pane._apply_search("dependency 59")
        assert section_titles(pane, "optional") == {"Optional Dependency 59 (#test_dependency_59)"}
        assert pane.stack.get_visible_child_name() == "content"
        assert not pane._opt_toggle_btn.get_visible()

        pane._apply_search("optional dependency")
        assert len(section_records(pane, "optional")) == 25
        assert pane._opt_toggle_btn.get_visible()
        pane._opt_toggle_btn.emit("clicked")
        assert len(section_records(pane, "optional")) == 60
    finally:
        pane._on_destroy()


def test_metric_card_native_activation_toggles_filter(analyzer):
    pane, jobs = analyzer
    window = Gtk.Window(child=pane)
    button = pane.card_missing_required.get_parent()
    assert isinstance(button, Gtk.ToggleButton)
    try:
        Gtk.Widget.set_visible(window, True)
        pane.refresh_data()
        jobs[-1][1](overview(7))
        assert button.grab_focus()
        assert window.get_focus() is button
        assert button.activate()
        wait_until(button.get_active)
        assert pane.group_missing_required.get_visible()
        assert not pane.group_downloaded.get_visible()
        assert button.activate()
        wait_until(lambda: not button.get_active())
        assert pane.group_downloaded.get_visible()
    finally:
        window.destroy()


def test_viewport_page_size_change_requests_draw_until_teardown(analyzer, monkeypatch):
    pane, _jobs = analyzer
    adjustment = pane.scrolled.get_vadjustment()
    adjustment.configure(0, 0, 500, 1, 20, 50)
    draw = MagicMock()
    monkeypatch.setattr(pane.row_list, "queue_draw", draw)

    adjustment.set_page_size(150)
    assert adjustment.get_value() == 0
    draw.assert_called_once_with()

    pane._on_destroy()
    draw.reset_mock()
    adjustment.set_page_size(200)
    draw.assert_not_called()


def test_tools_section_dependency_analyzer_nav_item() -> None:
    """Test ToolsSection includes Dependency Analyzer row, badge, and triggers callback."""
    mock_win = MagicMock()
    callback_called = False

    def on_open_analyzer() -> None:
        nonlocal callback_called
        callback_called = True

    section = ToolsSection(mock_win, on_open_missing_deps=on_open_analyzer)
    assert hasattr(section, "missing_deps_row")
    assert hasattr(section, "missing_deps_badge")
    assert section.missing_deps_row is not None

    # Badge manipulation
    assert not section.missing_deps_badge.get_visible()
    section.set_missing_deps_badge_count(3)
    assert section.missing_deps_badge.get_visible()
    assert section.missing_deps_badge.get_label() == "3"

    section.set_missing_deps_badge_count(0)
    assert not section.missing_deps_badge.get_visible()

    # Trigger callback
    mock_nav_list = MagicMock()
    section.attach_to_list(mock_nav_list)
    mock_nav_list.append.assert_any_call(section.missing_deps_row)


def test_dependency_analyzer_pane_initialization() -> None:
    """Test DependencyAnalyzerPane builds all required UI elements."""
    mock_win = MagicMock()
    mock_win.current_game = "test_game"
    mock_mgr = MagicMock()

    pane = DependencyAnalyzerPane(window=mock_win, manager=mock_mgr)

    # Core widgets
    assert pane.header_bar is not None
    assert pane.title_widget is not None
    assert pane.search_entry is not None
    assert pane.stack is not None
    assert pane.scrolled is not None

    # Metric Cards
    assert pane.card_missing_required is not None
    assert pane.card_downloaded is not None
    assert pane.card_missing_optional is not None
    assert pane.card_affected is not None
    assert pane.card_conflicts is not None
    assert pane.card_overrides is not None

    # Groups
    assert pane.group_missing_required is not None
    assert pane.group_downloaded is not None
    assert pane.group_missing_optional is not None
    assert pane.group_conflicts is not None
    assert pane.group_overrides is not None

    # Empty State Buttons
    empty_actions = pane.empty_status.get_child()
    assert isinstance(empty_actions, Gtk.Box)
    empty_buttons = []
    w = empty_actions.get_first_child()
    while w:
        if isinstance(w, Gtk.Button):
            empty_buttons.append(w)
        w = w.get_next_sibling()
    assert len(empty_buttons) > 0
    search_btn = pane.empty_search_status.get_child()
    assert search_btn is not None

    pane._on_destroy()


def test_dependency_analyzer_pane_metrics_and_batch_enable() -> None:
    """Test DependencyAnalyzerPane updates metric cards and shows batch enable button."""
    mock_win = MagicMock()
    mock_win.current_game = "test_game"
    mock_mgr = MagicMock()

    pane = DependencyAnalyzerPane(window=mock_win, manager=mock_mgr)

    test_data = {
        "items": [
            {
                "req_mod_uid": "c1eadddb-e1c2-5adf-9f58-198d45560e11",
                "req_mod_name": "Test Missing Hard",
                "is_optional": False,
                "is_downloaded": False,
                "required_by": [
                    {"mod_uid": "27f9c579-86a8-52e2-a419-b6a1dde2e6f8", "title": "Parent Mod 1"}
                ],
            },
            {
                "req_mod_uid": "69ef0155-d7ae-5917-91a6-5575e802eac4",
                "req_mod_name": "Test Downloaded Inactive",
                "is_optional": False,
                "is_downloaded": True,
                "required_by": [
                    {"mod_uid": "27f9c579-86a8-52e2-a419-b6a1dde2e6f8", "title": "Parent Mod 1"}
                ],
            },
            {
                "req_mod_uid": "999ffa3d-a076-544c-9cbb-8636320d0c9e",
                "req_mod_name": "Test Optional Missing",
                "is_optional": True,
                "is_downloaded": False,
                "required_by": [
                    {"mod_uid": "7c38d926-28b5-5369-941e-1ccb751943be", "title": "Parent Mod 2"}
                ],
            },
        ],
        "affected_mods": [
            {
                "mod_uid": "27f9c579-86a8-52e2-a419-b6a1dde2e6f8",
                "title": "Parent Mod 1",
                "missing": ["Test Missing Hard"],
                "disabled": ["Test Downloaded Inactive"],
            }
        ],
        "conflicts": [
            {
                "type": "cycle",
                "title": "Circular Dependency",
                "description": "Mod A -> Mod B -> Mod A",
                "cycle_ids": ["A", "B"],
            }
        ],
        "aliases": [
            {
                "source_mod_uid": "b8e31a03-3b82-55d6-8a62-c390cebb5ace",
                "target_mod_uid": "69ef0155-d7ae-5917-91a6-5575e802eac4",
                "target_mod_name": "Mod 200",
            }
        ],
        "ignored_rules": [
            {
                "req_mod_uid": "c224b2d3-20f3-57a5-a10e-c2817f7d58af",
                "req_mod_name": "Ignored Mod",
                "parents": ["27f9c579-86a8-52e2-a419-b6a1dde2e6f8"],
            }
        ],
    }

    pane._data = test_data
    pane._update_metrics(test_data)

    assert pane.card_missing_required.value_label.get_text() == "1"
    assert pane.card_downloaded.value_label.get_text() == "1"
    assert pane.card_missing_optional.value_label.get_text() == "1"
    assert pane.card_affected.value_label.get_text() == "1"
    assert pane.card_conflicts.value_label.get_text() == "1"
    assert pane.card_overrides.value_label.get_text() == "2"

    # Batch enable button should be visible because downloaded items exist
    assert pane.btn_enable_all.get_visible()

    # Window badge update should be called strictly with hard_missing (1)
    mock_win.update_missing_deps_badge.assert_called_with(1)

    pane._on_destroy()


def test_dependency_analyzer_pane_render_and_filter() -> None:
    """Test DependencyAnalyzerPane renders grouped rows and handles filter switching."""
    mock_win = MagicMock()
    mock_win.current_game = "test_game"
    mock_mgr = MagicMock()

    pane = DependencyAnalyzerPane(window=mock_win, manager=mock_mgr)

    test_data = {
        "items": [
            {
                "req_mod_uid": "c1eadddb-e1c2-5adf-9f58-198d45560e11",
                "req_mod_name": "Test Missing Hard",
                "is_optional": False,
                "is_downloaded": False,
                "required_by": [
                    {"mod_uid": "27f9c579-86a8-52e2-a419-b6a1dde2e6f8", "title": "Parent Mod 1"}
                ],
            },
            {
                "req_mod_uid": "69ef0155-d7ae-5917-91a6-5575e802eac4",
                "req_mod_name": "Test Downloaded Inactive",
                "is_optional": False,
                "is_downloaded": True,
                "required_by": [
                    {"mod_uid": "27f9c579-86a8-52e2-a419-b6a1dde2e6f8", "title": "Parent Mod 1"}
                ],
            },
            {
                "req_mod_uid": "999ffa3d-a076-544c-9cbb-8636320d0c9e",
                "req_mod_name": "Test Optional Missing",
                "is_optional": True,
                "is_downloaded": False,
                "required_by": [
                    {"mod_uid": "7c38d926-28b5-5369-941e-1ccb751943be", "title": "Parent Mod 2"}
                ],
            },
        ],
        "conflicts": [
            {
                "type": "cycle",
                "title": "Circular Reference",
                "description": "Mod A -> Mod B -> Mod A",
                "cycle_ids": ["A", "B"],
            }
        ],
        "aliases": [
            {
                "source_mod_uid": "b8e31a03-3b82-55d6-8a62-c390cebb5ace",
                "target_mod_uid": "69ef0155-d7ae-5917-91a6-5575e802eac4",
                "target_mod_name": "Mod 200",
            }
        ],
        "ignored_rules": [],
    }

    pane._data = test_data
    pane._current_filter = "all"
    pane._render_items()

    # With "all", active groups with items should be visible
    assert pane.group_missing_required.get_visible()
    assert pane.group_downloaded.get_visible()
    assert pane.group_missing_optional.get_visible()
    assert pane.group_conflicts.get_visible()
    assert pane.group_overrides.get_visible()

    # Clicking the card filters the rows to required dependencies.
    card_button = pane.card_missing_required.get_parent()
    card_button.emit("clicked")
    assert pane._current_filter == "required"
    assert pane.card_missing_required.has_css_class("active-filter")
    assert pane.group_missing_required.get_visible()
    assert not pane.group_downloaded.get_visible()
    assert not pane.group_missing_optional.get_visible()
    assert not pane.group_conflicts.get_visible()

    # Clicking active card again toggles back to "all"
    card_button.emit("clicked")
    assert pane._current_filter == "all"
    assert not pane.card_missing_required.has_css_class("active-filter")
    assert pane.group_downloaded.get_visible()

    # Switch filter to "downloaded"
    pane.set_filter("downloaded")
    assert not pane.group_missing_required.get_visible()
    assert pane.group_downloaded.get_visible()

    # Search filter matching only "Optional"
    pane.set_filter("all")
    pane._apply_search("optional")
    assert not pane.group_missing_required.get_visible()
    assert not pane.group_downloaded.get_visible()
    assert pane.group_missing_optional.get_visible()

    # Search filter with no match switches stack to empty_search
    pane._apply_search("nonexistent_item_xyz")
    assert pane.stack.get_visible_child_name() == "empty_search"

    # Reset search and filter restores "all"
    pane._reset_search_and_filter()
    assert pane._current_filter == "all"
    assert pane._search_text == ""
    assert pane.stack.get_visible_child_name() == "content"

    # Test collapsible category section behavior
    assert pane.group_missing_required.is_expanded
    assert section_records(pane, "required")

    # Toggle collapse via toggle_btn or toggle_expanded
    pane.group_missing_required.toggle_expanded()
    assert not pane.group_missing_required.is_expanded
    assert not section_records(pane, "required")

    # Toggle expand again
    pane.group_missing_required.toggle_expanded()
    assert pane.group_missing_required.is_expanded
    assert section_records(pane, "required")

    pane._on_destroy()


def test_dependency_analyzer_pane_enable_and_empty_state(monkeypatch) -> None:
    """Test enable action invocation and empty state display when no issues exist."""
    mock_win = MagicMock()
    mock_win.current_game = "test_game"
    mock_mgr = MagicMock()

    pane = DependencyAnalyzerPane(window=mock_win, manager=mock_mgr)

    # Empty data
    empty_data = {
        "items": [],
        "conflicts": [],
        "aliases": [],
        "ignored_rules": [],
    }
    pane._data = empty_data
    pane._render_items()

    # Should switch stack to "empty"
    assert pane.stack.get_visible_child_name() == "empty"

    # Test enable mod triggers window.on_enable_mod
    toast = MagicMock()
    monkeypatch.setattr(pane, "_show_toast", toast)
    pane._on_enable_mod("69ef0155-d7ae-5917-91a6-5575e802eac4", "Test Mod")
    mock_win.on_enable_mod.assert_called_once()
    toast.assert_not_called()

    # Test conflict row has no navigate-to-modlist button (only graph button)
    conflict = {
        "type": "cycle",
        "title": "Circular Reference",
        "description": "Mod A -> Mod B -> Mod A",
        "cycle_ids": ["A", "B"],
    }
    c_row = pane._create_conflict_row(conflict)
    assert c_row is not None

    # Test alias row formatting with metadata
    alias_data = {
        "source_mod_uid": "887d8e21-621c-5aa2-95e5-b9de05cb588f",
        "source_mod_name": "Test Shop Extension",
        "target_mod_uid": "f255e450-93d3-50d8-8234-0f0715de3f69",
        "target_mod_name": "Test Shop Framework",
    }
    a_row = pane._create_alias_row(alias_data)
    assert (
        "Test Shop Extension (#887d8e21-621c-5aa2-95e5-b9de05cb588f) aliased to "
        "Test Shop Framework (#f255e450-93d3-50d8-8234-0f0715de3f69)" in a_row.get_title()
    )

    # Test open dependency graph delegates to window.open_dependency_graph
    pane._on_open_dep_graph()
    mock_win.open_dependency_graph.assert_called_once()
    pane._on_destroy()


def test_dependency_analyzer_show_all_optional_toggle() -> None:
    from dunamodmanager.core.i18n import translate

    mock_win = MagicMock()
    mock_win.current_game = "test_game"
    mock_mgr = MagicMock()
    pane = DependencyAnalyzerPane(window=mock_win, manager=mock_mgr)

    # 30 optional items to trigger toggle button (> 25)
    items = [
        {
            "req_mod_uid": f"opt_{i}",
            "req_mod_name": f"Opt Mod {i}",
            "is_optional": True,
            "is_downloaded": False,
        }
        for i in range(30)
    ]
    pane._data = {
        "items": items,
        "conflicts": [],
        "aliases": [],
        "ignored_rules": [],
    }
    pane._render_items()

    assert pane._opt_toggle_btn is not None
    assert pane._opt_toggle_btn.get_visible() is True
    assert pane._opt_toggle_btn.get_label() == translate(
        "ui.dependency_analyzer.row.show_more_optional", count=30
    )

    # Toggle to show all
    pane._toggle_show_all_optional(True)
    assert pane._show_all_optional is True
    assert pane._opt_toggle_btn.get_label() == translate(
        "ui.dependency_analyzer.row.show_fewer_optional"
    )

    # Toggle back to collapse
    pane._toggle_show_all_optional(False)
    assert pane._show_all_optional is False
    assert pane._opt_toggle_btn.get_label() == translate(
        "ui.dependency_analyzer.row.show_more_optional", count=30
    )

    pane._on_destroy()


def test_dependency_analyzer_publishes_all_logical_rows_without_offscreen_widgets():
    window = MagicMock(current_game="test_game")
    pane = DependencyAnalyzerPane(window=window, manager=MagicMock())
    pane._data = overview(254)
    pane._render_items()
    assert pane.row_model.get_n_items() == 254
    assert pane._rendered_data == pane._data
    assert all(record.widget is None for record in pane.row_model)
    pane._apply_search("requirement row 249")
    assert pane.stack.get_visible_child_name() == "content"
    assert section_titles(pane, "required") == {"Requirement row 249 (#row_249)"}
    pane._reset_search_and_filter()
    assert len(section_records(pane, "required")) > 100
    pane._on_destroy()
    assert pane.row_model.get_n_items() == pane.visible_model.get_n_items() == 0


def test_dependency_analyzer_on_optional_clicked(monkeypatch: pytest.MonkeyPatch) -> None:
    """Test _on_optional_clicked marks requirement as optional for all."""
    mock_win = MagicMock()
    mock_win.current_game = "test_game"
    mock_mgr = MagicMock()
    pane = DependencyAnalyzerPane(window=mock_win, manager=mock_mgr)

    # Synchronous background dispatch
    monkeypatch.setattr(
        "dunamodmanager.gui.views.dependency_analyzer_pane.run_in_background",
        run_in_background_sync,
    )

    pane._on_optional_clicked("req_123", "Test Mod")

    mock_mgr.set_optional_dependency_for_all.assert_called_once_with(
        pane.current_game, "req_123", True
    )
    pane._on_destroy()


@pytest.fixture
def analyzer(monkeypatch):
    window = MagicMock()
    window.current_game = "test_game"
    window.stack = None
    pane = DependencyAnalyzerPane(window=window, manager=MagicMock())
    jobs = []
    monkeypatch.setattr(
        "dunamodmanager.gui.views.dependency_analyzer_pane.run_in_background",
        lambda task, success, error: jobs.append((task, success, error)),
    )
    yield pane, jobs
    pane._on_destroy()


def overview(count, prefix="row"):
    """A nonempty overview containing every actionable dependency section."""
    return {
        "items": [
            {
                "req_mod_uid": f"{prefix}_{i}",
                "req_mod_name": f"Requirement {prefix} {i}",
                "is_optional": i % 3 == 1,
                "is_downloaded": False,
            }
            for i in range(count - 4)
        ]
        + [
            {
                "req_mod_uid": f"{prefix}_download",
                "req_mod_name": f"Downloaded {prefix}",
                "is_downloaded": True,
                "replacement_mod_uid": f"{prefix}_replacement",
            }
        ],
        "conflicts": [{"title": f"Cycle {prefix}", "description": "A -> B -> A"}],
        "aliases": [
            {
                "source_mod_uid": f"{prefix}_source",
                "target_mod_uid": f"{prefix}_target",
                "target_mod_name": f"Target {prefix}",
                "is_global": False,
                "scoped_mod_uid": f"{prefix}_parent",
            }
        ],
        "ignored_rules": [{"req_mod_uid": f"{prefix}_ignored", "req_mod_name": "Ignored"}],
    }


def buttons(widget):
    """Find actionable controls without assuming a particular widget hierarchy."""
    if isinstance(widget, Gtk.Button):
        yield widget
    child = widget.get_first_child()
    while child is not None:
        yield from buttons(child)
        child = child.get_next_sibling()


def click_tooltip(widget, key):
    from dunamodmanager.core.i18n import translate

    matches = [b for b in buttons(widget) if b.get_tooltip_text() == translate(key)]
    assert len(matches) == 1
    matches[0].emit("clicked")


def _button_with_label(widget, label):
    from gi.repository import Gtk

    from tests.async_helpers import find_widgets

    (button,) = [
        button for button in find_widgets(widget, Gtk.Button) if button.get_label() == label
    ]
    return button


def _set_dialog_entries(dialog, prefix, values):
    from gi.repository import Adw

    from dunamodmanager.core.i18n import translate
    from tests.async_helpers import find_widgets

    rows = {row.get_title(): row for row in find_widgets(dialog, Adw.EntryRow)}
    for key, value in values.items():
        rows[translate(f"{prefix}.{key}")].set_text(value)


def _capture_dialog(monkeypatch, module, name):
    dialogs = []
    dialog_class = getattr(module, name)
    present = dialog_class.present

    def capture(dialog):
        dialogs.append(dialog)
        present(dialog)

    monkeypatch.setattr(dialog_class, "present", capture)
    return dialogs


@pytest.fixture
def override_editor(monkeypatch):
    from dunamodmanager.gui.views import dependency_analyzer_pane

    monkeypatch.setattr(dependency_analyzer_pane, "run_in_background", run_in_background_sync)
    window = Gtk.Window()
    window.current_game = "test_game"
    manager = MagicMock()
    manager.db.identities.get.return_value = None
    manager.db.identities.get_by_provider_id.return_value = None
    manager.db.get_installed_mod_summaries.return_value = []
    manager.find_dependencies_overview.return_value = {"aliases": [], "ignored_rules": []}
    pane = DependencyAnalyzerPane(window=window, manager=manager)
    window.set_child(pane)
    try:
        pane.refresh_data()
        pane.set_filter("overrides")
        yield pane, manager
    finally:
        pane._on_destroy()
        window.destroy()


def test_analyzer_global_dependency_replacements_crud(override_editor, monkeypatch):
    from gi.repository import Pango

    from dunamodmanager.core.i18n import translate
    from dunamodmanager.gui import symbolic_icons as icons
    from dunamodmanager.gui.components.search_picker import SearchPicker
    from dunamodmanager.gui.dependency_graph.dialogs import dependency_alias
    from tests.async_helpers import find_widgets

    pane, manager = override_editor
    fields = "ui.dependency_analyzer.dependency_alias"
    hostile_name = "<b>Replacement</b> & Standalone"
    edited_notes = "Required by <addon> & peers"
    aliases = manager.find_dependencies_overview.return_value["aliases"]
    manager.db.get_installed_mod_summaries.return_value = [
        {
            "mod_uid": "new_dep",
            "title": hostile_name,
            "provider_mod_id": "600",
            "status": "Enabled",
            "source": "nexus",
        },
        *(
            {
                "mod_uid": f"test_replacement_{index}",
                "title": f"Replacement Option {index}",
                "status": "Downloaded",
            }
            for index in range(5)
        ),
    ]

    def save_alias(_game, **alias):
        aliases[:] = [alias]

    manager.set_dependency_alias.side_effect = save_alias
    manager.remove_dependency_alias.side_effect = lambda *_args, **_kwargs: aliases.clear()
    from dunamodmanager.gui.dependency_graph.dialogs import base as dialog_base

    dialogs = _capture_dialog(monkeypatch, dependency_alias, "DependencyAliasDialog")
    monkeypatch.setattr(dialog_base, "run_in_background", run_in_background_sync)

    assert pane.override_menu.activate_action("overrides.replacement", None)
    (dialog,) = dialogs
    Gtk.Widget.set_visible(dialog, True)
    _set_dialog_entries(dialog, fields, {"source_id_title": "old_dep"})
    (picker,) = find_widgets(dialog, SearchPicker)
    picker.search_entry.set_text("Replacement")
    adjustment = picker.scrolled.get_vadjustment()
    wait_until(lambda: adjustment.get_upper() > adjustment.get_page_size() > 0)
    overflow_page = adjustment.get_page_size()
    last_row = picker.suggestions_list.get_row_at_index(5)
    assert adjustment.get_upper() - overflow_page == pytest.approx(
        last_row.measure(Gtk.Orientation.VERTICAL, last_row.get_width()).natural
    )

    picker.search_entry.set_text("600")
    wait_until(lambda: 0 < adjustment.get_upper() == adjustment.get_page_size() < overflow_page)
    result = picker.suggestions_list.get_row_at_index(0)
    assert result.get_title() == hostile_name
    assert not result.get_subtitle()
    status_icon = next(icon for icon in find_widgets(result, Gtk.Image) if icon.get_tooltip_text())
    assert status_icon.get_icon_name() == icons.ENABLED
    searches = []
    picker.search_entry.connect("search-changed", lambda entry: searches.append(entry.get_text()))
    picker.suggestions_list.emit("row-activated", result)
    wait_until(lambda: hostile_name in searches)
    assert picker.search_entry.get_text() == hostile_name
    assert not picker.scrolled.get_visible()

    _button_with_label(dialog, translate("ui.common.add")).emit("clicked")
    manager.set_dependency_alias.assert_called_once_with(
        pane.current_game,
        source_mod_uid="old_dep",
        target_mod_uid="new_dep",
        target_mod_name=hostile_name,
        is_global=True,
        notes="",
    )

    from tests.async_helpers import widget_markup_label

    row = action_row(pane, "overrides")
    assert hostile_name in Pango.parse_markup(widget_markup_label(row, "title"), -1, "\x00")[2]
    click_tooltip(row, "ui.dependency_analyzer.row.edit_alias_tooltip")
    _, editor = dialogs
    _set_dialog_entries(editor, fields, {"notes_title": edited_notes})
    _button_with_label(editor, translate("ui.common.save")).emit("clicked")
    assert aliases[0]["notes"] == edited_notes
    row = action_row(pane, "overrides")
    assert Pango.parse_markup(widget_markup_label(row, "subtitle"), -1, "\x00")[2] == edited_notes

    click_tooltip(row, "ui.dependency_analyzer.row.remove_override_tooltip")
    manager.remove_dependency_alias.assert_called_once_with(
        pane.current_game, "old_dep", is_global=True, scoped_mod_uid="", target_mod_uid="new_dep"
    )
    assert not section_records(pane, "overrides")


def test_analyzer_ignored_dependencies_crud(override_editor, monkeypatch):
    from gi.repository import Pango

    from dunamodmanager.core.i18n import translate
    from dunamodmanager.gui import dependency_graph
    from dunamodmanager.gui.dependency_graph.dialogs import add_ignored_dependency
    from tests.async_helpers import find_widgets

    pane, manager = override_editor
    hostile_name = "<b>Requirement</b> & Dependency"
    parents = {"parent_mod": "Parent & <addon>", "other_mod": "Other Parent"}
    requirements = [
        {"req_mod_uid": "required_mod", "mod_uid": uid, "is_ignored": False} for uid in parents
    ]
    manager.db.get_all_requirements_for_game.return_value = requirements
    manager.db.get_installed_mod_summaries.return_value = [
        {"mod_uid": uid, "title": title} for uid, title in parents.items()
    ]
    ignored = manager.find_dependencies_overview.return_value["ignored_rules"]

    def save_ignored(_game, _req_id, selected, _all_parents):
        for requirement in requirements:
            requirement["is_ignored"] = requirement["mod_uid"] in selected
        ignored[:] = [
            {
                "req_mod_uid": "required_mod",
                "req_mod_name": hostile_name,
                "ignored_parents": [{"title": parents[uid]} for uid in selected],
                "total_dependents": len(parents),
                "is_altogether": len(selected) == len(parents),
            }
        ]

    manager.set_ignored_dependency_selective.side_effect = save_ignored
    manager.set_ignored_dependency_for_all.side_effect = lambda *_args, **_kwargs: ignored.clear()
    from dunamodmanager.gui.dependency_graph.dialogs import base as dialog_base

    add_dialogs = _capture_dialog(monkeypatch, add_ignored_dependency, "AddIgnoredDependencyDialog")
    selectors = _capture_dialog(monkeypatch, dependency_graph, "IgnoredDependencySelectorDialog")
    monkeypatch.setattr(dialog_base, "run_in_background", run_in_background_sync)

    assert pane.override_menu.activate_action("overrides.ignored", None)
    (dialog,) = add_dialogs
    _set_dialog_entries(
        dialog,
        "ui.dependency_analyzer.add_ignored_dependency",
        {"mod_id_title": "required_mod", "mod_name_title": hostile_name},
    )
    _button_with_label(dialog, translate("ui.common.next")).emit("clicked")
    (select_dialog,) = selectors
    first, second = find_widgets(select_dialog, Gtk.CheckButton)
    assert not first.get_active() and not second.get_active()
    first.set_active(True)
    _button_with_label(select_dialog, translate("ui.common.save")).emit("clicked")
    manager.set_ignored_dependency_selective.assert_called_once_with(
        pane.current_game, "required_mod", ["parent_mod"], list(parents)
    )

    from tests.async_helpers import widget_markup_label

    row = action_row(pane, "overrides")
    assert hostile_name in Pango.parse_markup(widget_markup_label(row, "title"), -1, "\x00")[2]
    assert (
        parents["parent_mod"]
        in Pango.parse_markup(widget_markup_label(row, "subtitle"), -1, "\x00")[2]
    )
    click_tooltip(row, "ui.dependency_analyzer.row.edit_ignored_tooltip")
    _, editor = selectors
    first, second = find_widgets(editor, Gtk.CheckButton)
    assert first.get_active() and not second.get_active()
    first.set_active(False)
    second.set_active(True)
    _button_with_label(editor, translate("ui.common.save")).emit("clicked")
    assert ignored[0]["ignored_parents"] == [{"title": parents["other_mod"]}]
    row = action_row(pane, "overrides")
    assert (
        parents["other_mod"]
        in Pango.parse_markup(widget_markup_label(row, "subtitle"), -1, "\x00")[2]
    )

    click_tooltip(row, "ui.dependency_analyzer.row.remove_override_tooltip")
    manager.set_ignored_dependency_for_all.assert_called_once_with(
        pane.current_game, "required_mod", is_ignored=False
    )
    assert not section_records(pane, "overrides")


@pytest.mark.parametrize("count", [104, 254])
def test_overview_sections_filters_expansion_and_actions(analyzer, monkeypatch, count):
    pane, jobs = analyzer
    pane.refresh_data()
    jobs[-1][1](overview(count))
    required = {f"Requirement row {i} (#row_{i})" for i in range(count - 4) if i % 3 != 1}
    optional = {f"Requirement row {i} (#row_{i})" for i in range(count - 4) if i % 3 == 1}
    assert section_titles(pane, "required") == required
    assert section_titles(pane, "optional") < optional
    pane._opt_toggle_btn.emit("clicked")
    assert section_titles(pane, "optional") == optional
    pane._opt_toggle_btn.emit("clicked")
    assert section_titles(pane, "optional") < optional
    assert section_titles(pane, "downloaded") == {"Downloaded row (#row_download)"}
    assert section_titles(pane, "conflicts") == {"Cycle row"}
    pane.set_filter("overrides")
    assert section_titles(pane, "overrides")
    pane.set_filter("downloaded")
    assert pane.group_downloaded.get_visible()
    assert not pane.group_missing_required.get_visible()
    pane._apply_search("no such dependency")
    assert pane.stack.get_visible_child_name() == "empty_search"
    pane._reset_search_and_filter()
    assert pane.stack.get_visible_child_name() == "content"

    enable = MagicMock()
    ignore = MagicMock()
    alias = MagicMock()
    graph = MagicMock()
    remove_ignored = MagicMock()
    monkeypatch.setattr(pane, "_on_enable_mod", enable)
    monkeypatch.setattr(pane, "_on_ignore_clicked", ignore)
    monkeypatch.setattr(pane, "_on_remove_alias", alias)
    monkeypatch.setattr(pane, "_on_open_dep_graph", graph)
    monkeypatch.setattr(pane, "_on_remove_ignored", remove_ignored)
    click_tooltip(action_row(pane, "downloaded"), "ui.dependency_analyzer.row.enable_tooltip")
    enable.assert_called_once_with("row_replacement", "Downloaded row")
    click_tooltip(
        action_row(pane, "required"),
        "ui.dependency_analyzer.row.ignore_tooltip",
    )
    ignore.assert_called_once_with("row_0", "Requirement row 0")
    click_tooltip(action_row(pane, "conflicts"), "ui.dependency_analyzer.open_graph_tooltip")
    graph.assert_called_once_with()
    pane.group_overrides.set_expanded(True)
    for button in (
        button
        for record in section_records(pane, "overrides")
        for button in buttons(record.spec.factory())
    ):
        from dunamodmanager.core.i18n import translate

        tooltip = translate("ui.dependency_analyzer.row.remove_override_tooltip")
        if button.get_tooltip_text() == tooltip:
            button.emit("clicked")
    alias.assert_called_once_with(
        "row_source", "row_target", is_global=False, scoped_mod_uid="row_parent"
    )
    remove_ignored.assert_called_once_with("row_ignored")


@pytest.mark.parametrize("interruption", ["refresh", "game", "profile", "no_game", "destroy"])
def test_refresh_interruption_rejects_stale_delivery(analyzer, interruption):
    from dunamodmanager.core.events import ProfileActivated, event_bus

    pane, jobs = analyzer
    pane.refresh_data()
    old_task, old_success, old_error = jobs[-1]
    old_success(overview(104, "old"))
    assert pane.row_model.get_n_items() == 104
    if interruption == "refresh":
        pane.refresh_data()
    elif interruption == "game":
        pane.on_game_changed("other_game")
    elif interruption == "profile":
        event_bus.publish(ProfileActivated(game_id="test_game", profile_id="other_profile"))
        ctx = GLib.MainContext.default()
        while ctx.pending():
            ctx.iteration(False)
        old_success(overview(254, "stale"))
        assert pane.row_model.get_n_items() == 104
        pane.refresh_data()
    elif interruption == "no_game":
        pane.on_game_changed("")
    else:
        pane._on_destroy()
    if interruption in ("refresh", "game", "profile"):
        jobs[-1][1](overview(104, "new"))
    records = tuple(pane.row_model)
    old_success(overview(254, "stale"))
    old_error(OSError("obsolete fetch failed"))
    assert tuple(pane.row_model) == records
    if interruption in ("refresh", "game", "profile"):
        assert section_titles(pane, "required") == {
            f"Requirement new {i} (#new_{i})" for i in range(100) if i % 3 != 1
        }
        assert pane.stack.get_visible_child_name() == "content"
    elif interruption == "no_game":
        assert pane.stack.get_visible_child_name() == "empty"
        assert not tuple(pane.row_model)
    else:
        pane.refresh_data()
        assert len(jobs) == 1
    pane.manager.find_dependencies_overview.return_value = {}
    old_task()
    pane.manager.find_dependencies_overview.assert_called_once_with("test_game")


def test_refresh_failure_clears_interrupted_results_and_recovers(analyzer):
    pane, jobs = analyzer
    pane.refresh_data()
    jobs[-1][1](overview(254, "old"))
    pane.refresh_data()
    pane.set_filter("required")
    assert pane.stack.get_visible_child_name() == "content"
    assert any("old" in title for title in section_titles(pane, "required"))
    pane.manager.find_dependencies_overview.side_effect = PermissionError("fetch rejected")
    with pytest.raises(PermissionError) as failure:
        jobs[-1][0]()
    jobs[-1][2](failure.value)
    pane.manager.find_dependencies_overview.side_effect = None
    assert pane.stack.get_visible_child_name() == "empty"
    assert section_titles(pane, "required") == set()
    pane._reset_search_and_filter()
    assert pane.stack.get_visible_child_name() == "empty"
    pane.refresh_data()
    jobs[-1][1](overview(104, "recovered"))
    assert pane.stack.get_visible_child_name() == "content"
    assert all("recovered" in t for t in section_titles(pane, "required"))
    pane.refresh_data()
    jobs[-1][1]({"items": [], "conflicts": [], "aliases": [], "ignored_rules": []})
    assert pane.stack.get_visible_child_name() == "empty"


def test_repeated_completed_refresh_preserves_actions_and_updates_changed_data(
    analyzer, monkeypatch
):
    from copy import deepcopy

    pane, jobs = analyzer
    data = overview(104)
    enabled = MagicMock()
    monkeypatch.setattr(pane, "_on_enable_mod", enabled)
    records = None
    for _ in range(3):
        pane.refresh_data()
        published = deepcopy(data)
        jobs[-1][1](published)
        if records is None:
            records = tuple(pane.row_model)
        else:
            assert tuple(pane.row_model) == records
        click_tooltip(action_row(pane, "downloaded"), "ui.dependency_analyzer.row.enable_tooltip")
        assert pane.stack.get_visible_child_name() == "content"
    assert enabled.call_args_list == [call("row_replacement", "Downloaded row")] * 3

    # Mutating a previously published input must not mutate the saved rendering snapshot.
    data = published
    data["items"][-1]["replacement_mod_uid"] = "changed_target"
    data["items"][-1]["req_mod_name"] = "Changed download"
    pane.refresh_data()
    jobs[-1][1](data)
    assert section_titles(pane, "downloaded") == {"Changed download (#row_download)"}
    click_tooltip(action_row(pane, "downloaded"), "ui.dependency_analyzer.row.enable_tooltip")
    enabled.assert_called_with("changed_target", "Changed download")


def test_changed_overview_reuses_unchanged_rows_and_preserves_order(analyzer):
    from copy import deepcopy

    pane, jobs = analyzer
    pane.refresh_data()
    data0 = overview(104, "base")
    jobs[-1][1](deepcopy(data0))

    req_rows_before = section_records(pane, "required", visible=False)
    opt_rows_before = section_records(pane, "optional", visible=False)
    assert pane._opt_toggle_btn is not None
    assert len(req_rows_before) >= 5

    # Modify overview: insert one new required item at front, edit the second required item,
    # remove first optional item (shifting remaining optional indices).
    data1 = deepcopy(data0)
    req_indices = [
        i
        for i, it in enumerate(data1["items"])
        if not it.get("is_optional") and not it.get("is_downloaded")
    ]
    edited_pos = req_indices[1]
    edited_uid = data1["items"][edited_pos]["req_mod_uid"]
    data1["items"][edited_pos]["req_mod_name"] = "Edited Requirement"
    new_req = {
        "req_mod_uid": "req_inserted_0",
        "provider_mod_id": "99990",
        "req_mod_name": "Inserted Top Requirement",
        "is_optional": False,
        "is_downloaded": False,
        "notes": "",
        "required_by": [{"mod_uid": "parent_0", "title": "Parent 0"}],
    }
    first_opt_pos = next(i for i, it in enumerate(data1["items"]) if it.get("is_optional"))
    removed_opt_uid = data1["items"][first_opt_pos]["req_mod_uid"]
    data1["items"].pop(first_opt_pos)
    data1["items"].insert(0, new_req)

    pane.refresh_data()
    jobs[-1][1](data1)

    req_rows_after = section_records(pane, "required", visible=False)
    assert req_rows_after[0].spec.factory().get_title() == "Inserted Top Requirement (#99990)"
    assert req_rows_after[1] is req_rows_before[0]
    assert req_rows_after[2].spec.factory().get_title() == f"Edited Requirement (#{edited_uid})"
    assert f"Edited Requirement (#{edited_uid})" in section_titles(pane, "required")
    # Unchanged logical rows preserve their identity, including offscreen records.
    assert req_rows_after[3] is req_rows_before[2]
    assert req_rows_after[-1] is req_rows_before[-1]

    opt_rows_after = section_records(pane, "optional", visible=False)
    assert not any(f"(#{removed_opt_uid})" in title for title in section_titles(pane, "optional"))
    assert opt_rows_after[0] is opt_rows_before[1]
    # Shifted optional row at index 24 is now visible by default when collapsed.
    assert opt_rows_after[24] in tuple(pane.visible_model)

    # Shrinking optional items to <= 25 removes the toggle button cleanly.
    data2 = deepcopy(data1)
    kept_opt = 0
    filtered_items = []
    for it in data2["items"]:
        if it.get("is_optional"):
            if kept_opt < 10:
                filtered_items.append(it)
                kept_opt += 1
        else:
            filtered_items.append(it)
    data2["items"] = filtered_items
    pane.refresh_data()
    jobs[-1][1](data2)

    assert pane._opt_toggle_btn is None
    assert len(section_records(pane, "optional", visible=False)) == 10
    assert pane.stack.get_visible_child_name() == "content"


def test_game_switch_replaces_logical_records_with_identical_payload(analyzer):
    from copy import deepcopy

    pane, jobs = analyzer
    data = overview(104, "alpha")
    pane.refresh_data()
    jobs[-1][1](deepcopy(data))
    records = tuple(pane.row_model)
    pane.on_game_changed("other_test_game")
    jobs[-1][1](deepcopy(data))
    assert pane.row_model.get_n_items() == 104
    assert all(record not in records for record in pane.row_model)
    assert all(record.spec.key[0] == "other_test_game" for record in pane.row_model)


def test_section_collapse_preserves_logical_records_and_restores_actions(analyzer):
    pane, jobs = analyzer
    pane.refresh_data()
    jobs[-1][1](overview(254))
    records = tuple(pane.row_model)
    pane.group_missing_required.toggle_btn.emit("clicked")
    assert not section_records(pane, "required")
    assert tuple(pane.row_model) == records
    pane.group_missing_required.toggle_btn.emit("clicked")
    assert section_records(pane, "required")
    assert tuple(pane.row_model) == records
    ignored = MagicMock()
    pane._on_ignore_clicked = ignored
    click_tooltip(action_row(pane, "required"), "ui.dependency_analyzer.row.ignore_tooltip")
    ignored.assert_called_once_with("row_0", "Requirement row 0")


def wait_for_viewport(pane):
    """Wait for the current model to allocate and paint in a real native window."""
    records = tuple(pane.visible_model)
    painted = []
    clock = pane.get_frame_clock()
    assert clock is not None

    def complete():
        if tuple(pane.visible_model) != records or pane.row_list.get_height() <= 0:
            return False
        has_spec_records = any(record.spec is not None for record in records)
        observed_materialized = False
        for record in records:
            if record.spec is None or record.cell is None or not record.cell.get_mapped():
                continue
            ok, bounds = record.cell.compute_bounds(pane.scrolled)
            if (
                ok
                and bounds.get_y() < pane.scrolled.get_height()
                and bounds.get_y() + bounds.get_height() > 0
            ):
                if (
                    record.widget is None
                    or not record.widget.get_mapped()
                    or record.widget.get_height() <= 0
                ):
                    return False
                observed_materialized = True
        if has_spec_records and not observed_materialized:
            return False
        return True

    if complete() and not pane._viewport_dirty and not pane._materialize_source:
        return

    handler = clock.connect_after("after-paint", lambda *_: painted.append(complete()))
    try:
        clock.begin_updating()
        pane.row_list.queue_allocate()
        wait_until(
            lambda: (
                bool(painted)
                and painted[-1]
                and not pane._viewport_dirty
                and not pane._materialize_source
            )
        )
    finally:
        clock.end_updating()
        clock.disconnect(handler)


def test_native_viewport_offscreen_navigation_focus_actions_and_release(analyzer, monkeypatch):
    count = 104
    pane, jobs = analyzer
    window = Gtk.Window()
    window.set_default_size(1000, 800)
    window.set_child(pane)
    Gtk.Widget.set_visible(window, True)
    try:
        pane.refresh_data()
        jobs[-1][1](overview(count))
        wait_for_viewport(pane)
        pane._toggle_show_all_optional(True)
        pane.group_overrides.set_expanded(True)
        wait_for_viewport(pane)
        records = tuple(pane.row_model)
        last = records[-1]
        position = tuple(pane.visible_model).index(last)
        assert pane.row_list.grab_focus()
        pane.row_list.scroll_to(position, Gtk.ListScrollFlags.FOCUS, None)
        wait_for_viewport(pane)
        if last.widget is None:
            # GTK 4.14 can stop one row short when newly expanded rows refine heights mid-scroll.
            pane.row_list.scroll_to(position, Gtk.ListScrollFlags.FOCUS, None)
            wait_for_viewport(pane)
        wait_until(
            lambda: (
                last.widget is not None
                and last.widget.get_height() > 0
                and window.get_focus() is not None
                and window.get_focus().is_ancestor(pane.row_list)
            )
        )
        removed = MagicMock()
        monkeypatch.setattr(pane, "_on_remove_ignored", removed)
        click_tooltip(last.widget, "ui.dependency_analyzer.row.remove_override_tooltip")
        removed.assert_called_once_with("row_ignored")

        # Search reaches a requirement that was outside the initial viewport.
        pane._apply_search(f"row_{count - 5}")
        wait_for_viewport(pane)
        matching = section_records(pane, "required")
        assert len(matching) == 1
        row = matching[0].widget
        assert row is not None and row.get_mapped()
        ignored = MagicMock()
        monkeypatch.setattr(pane, "_on_ignore_clicked", ignored)
        click_tooltip(row, "ui.dependency_analyzer.row.ignore_tooltip")
        ignored.assert_called_once_with(f"row_{count - 5}", f"Requirement row {count - 5}")
        button = next(buttons(row))
        assert button.grab_focus()
        assert window.get_focus() is button
        assert tuple(pane.row_model) == records
        pane._on_destroy()
        assert all(record.widget is None for record in records)
        assert pane.row_list.get_model() is None
    finally:
        pane._on_destroy()
        window.destroy()


def test_dynamic_titles_and_parent_text_survive_native_binding(analyzer):
    pane, jobs = analyzer
    window = Gtk.Window()
    window.set_default_size(1000, 800)
    window.set_child(pane)
    Gtk.Widget.set_visible(window, True)
    try:
        pane.refresh_data()
        jobs[-1][1](
            {
                "items": [
                    {
                        "req_mod_uid": "test_requirement",
                        "req_mod_name": "<Requirement & name>",
                        "required_by": [{"title": "<Parent & name>"}],
                        "notes": "<Notes & text>",
                    }
                ]
            }
        )
        wait_for_viewport(pane)
        from tests.async_helpers import widget_markup_label

        record = pane.row_model.get_item(0)
        assert (
            widget_markup_label(record.widget, "title")
            == "&lt;Requirement &amp; name&gt; (#test_requirement)"
        )
        subtitle_markup = widget_markup_label(record.widget, "subtitle")
        assert "&lt;Parent &amp; name&gt;" in subtitle_markup
        assert "&lt;Notes &amp; text&gt;" in subtitle_markup
        assert record.widget.get_width() <= pane.scrolled.get_width()
        assert record.widget.get_width() > 1
    finally:
        pane._on_destroy()
        window.destroy()


def test_partial_refresh_keeps_visible_action_identity_and_keyboard_focus(analyzer):
    from copy import deepcopy

    pane, jobs = analyzer
    window = Gtk.Window()
    window.set_default_size(1000, 800)
    window.set_child(pane)
    Gtk.Widget.set_visible(window, True)
    try:
        data = overview(254)
        pane.refresh_data()
        jobs[-1][1](deepcopy(data))
        wait_for_viewport(pane)
        record = section_records(pane, "required")[0]
        row = record.widget
        assert row is not None
        button = next(buttons(row))
        assert button.grab_focus()
        changed = deepcopy(data)
        changed["items"][2]["req_mod_name"] = "Edited requirement"
        changed["items"].insert(
            0, {"req_mod_uid": "inserted_requirement", "req_mod_name": "Inserted requirement"}
        )
        pane.refresh_data()
        jobs[-1][1](changed)
        wait_for_viewport(pane)
        assert record in tuple(pane.row_model)
        assert record.widget is row
        assert window.get_focus() is button
    finally:
        pane._on_destroy()
        window.destroy()


@pytest.fixture
def mounted_analyzer(analyzer):
    pane, jobs = analyzer
    window = Gtk.Window()
    window.set_default_size(1000, 800)
    window.set_child(pane)
    Gtk.Widget.set_visible(window, True)
    try:
        yield pane, jobs, window
    finally:
        pane._on_destroy()
        window.destroy()


def test_affected_card_filters_searches_and_focuses_parent_mod(mounted_analyzer):
    from dunamodmanager.core.i18n import translate

    pane, jobs, _window = mounted_analyzer
    pane.window.stack = MagicMock()
    del pane.window.focus_mod_in_list  # MainWindow exposes select_mod_by_id.
    button = pane.card_affected.get_parent()
    assert isinstance(button, Gtk.ToggleButton)
    title = "Parent <A & B>"
    first_parent = {
        "mod_uid": "parent_a",
        "title": title,
        "missing": ["Framework <A>"],
        "disabled": ["Utility B"],
    }
    second_parent = {
        "mod_uid": "parent_b",
        "title": "Parent B",
        "missing": ["Shared Lib"],
        "disabled": [],
    }
    data = overview(7)
    pane.refresh_data()
    jobs[-1][1]({**data, "affected_mods": [first_parent, second_parent]})

    assert pane.card_affected.value_label.get_text() == "2"
    assert section_records(pane, "required")
    assert button.activate()
    wait_until(button.get_active)
    wait_for_viewport(pane)
    records = section_records(pane, "affected")
    assert [record.widget.get_title() for record in records] == [title, "Parent B"]
    assert records[0].widget.get_subtitle() == "Missing: Framework <A> · Disabled: Utility B"
    assert records[1].widget.get_subtitle() == "Missing: Shared Lib"
    assert {record.spec.section for record in pane.visible_model if record.spec} == {"affected"}
    pane.window.stack.set_visible_child_name.assert_not_called()
    pane.window.select_mod_by_id.assert_not_called()

    pane.search_entry.set_text("utility b")
    wait_until(lambda: section_records(pane, "affected") == records[:1])
    wait_for_viewport(pane)
    tooltip = translate("ui.dependency_analyzer.row.focus_tooltip", name=title)
    next(b for b in buttons(records[0].widget) if b.get_tooltip_text() == tooltip).emit("clicked")
    pane.window.stack.set_visible_child_name.assert_called_once_with("list")
    pane.window.select_mod_by_id.assert_called_once_with("parent_a")

    pane.refresh_data()
    jobs[-1][1]({**data, "affected_mods": [second_parent]})
    assert button.get_active()
    assert pane.card_affected.value_label.get_text() == "1"
    assert pane.stack.get_visible_child_name() == "empty_search"
    pane.search_entry.set_text("")
    wait_until(lambda: section_titles(pane, "affected") == {"Parent B"})
    assert button.activate()
    wait_until(lambda: not button.get_active())
    assert section_records(pane, "required")


def test_virtual_rows_release_offscreen_widgets_and_rebind_current_actions(
    mounted_analyzer, monkeypatch
):
    pane, jobs, _window = mounted_analyzer
    pane.refresh_data()
    jobs[-1][1](
        {
            "items": [
                {"req_mod_uid": f"required_{i}", "req_mod_name": f"Requirement {i}"}
                for i in range(800)
            ]
        }
    )
    records = tuple(pane.row_model)
    first, last = records[0], records[-1]

    def is_ready(record):
        widget = record.widget
        return widget is not None and widget.get_mapped() and widget.get_height() > 0

    wait_until(lambda: is_ready(first))
    first_widget = first.widget
    assert 0 < sum(record.widget is not None for record in records) < len(records)
    adjustment = pane.scrolled.get_vadjustment()

    def _scroll_to_bottom() -> bool:
        target = max(0.0, adjustment.get_upper() - adjustment.get_page_size())
        if abs(adjustment.get_value() - target) > 1.0:
            adjustment.set_value(target)
        return first.widget is None and is_ready(last)

    wait_until(_scroll_to_bottom)
    ignored = MagicMock()
    monkeypatch.setattr(pane, "_on_ignore_clicked", ignored)
    click_tooltip(last.widget, "ui.dependency_analyzer.row.ignore_tooltip")
    ignored.assert_called_once_with("required_799", "Requirement 799")
    adjustment.set_value(0)
    wait_until(lambda: is_ready(first))
    assert first.widget is not first_widget
    click_tooltip(first.widget, "ui.dependency_analyzer.row.ignore_tooltip")
    ignored.assert_called_with("required_0", "Requirement 0")
    assert pane.row_model.get_n_items() == 800


def test_scroll_during_pending_viewport_work_materializes_row_after_next_paint(
    analyzer, monkeypatch
):
    import gi

    gi.require_version("Graphene", "1.0")
    from gi.repository import Graphene

    pane, jobs = analyzer
    pane.refresh_data()
    jobs[-1][1]({"items": [{"req_mod_uid": "required", "req_mod_name": "Requirement"}]})
    record = pane.row_model.get_item(0)
    item = MagicMock(spec=Gtk.ListItem)
    item.get_item.return_value = record
    pane._bind_list_item(None, item)
    cell = record.cell

    monkeypatch.setattr(pane.row_list, "get_mapped", lambda: True)
    monkeypatch.setattr(pane.scrolled, "get_height", lambda: 100)
    monkeypatch.setattr(cell, "get_width", lambda: 300)
    monkeypatch.setattr(cell, "get_height", lambda: 64)
    bounds = Graphene.Rect().init(0, 350, 300, 64)
    monkeypatch.setattr(cell, "compute_bounds", lambda _target: (True, bounds))
    adjustment = pane.scrolled.get_vadjustment()
    adjustment.configure(350, 0, 600, 1, 10, 100)

    idle_add = MagicMock(wraps=GLib.idle_add)
    monkeypatch.setattr(GLib, "idle_add", idle_add)

    def run_queued_materialization():
        callback = idle_add.call_args.args[0]
        assert GLib.source_remove(pane._materialize_source)
        assert callback() is False

    pane._after_viewport_paint(None)
    idle_add.assert_called_once()
    adjustment.set_value(0)
    # Run the pending pass before GTK has allocated the row for the new scroll position.
    run_queued_materialization()
    assert record.widget is None

    bounds.init(0, 0, 300, 64)
    pane._after_viewport_paint(None)
    assert idle_add.call_count == 2
    run_queued_materialization()

    ignored = MagicMock()
    monkeypatch.setattr(pane, "_on_ignore_clicked", ignored)
    assert record.widget is not None
    click_tooltip(record.widget, "ui.dependency_analyzer.row.ignore_tooltip")
    ignored.assert_called_once_with("required", "Requirement")


@pytest.mark.parametrize("interruption", ["refresh", "game", "destroy"])
def test_cancelled_viewport_delivery_cannot_mutate_new_context(
    mounted_analyzer, monkeypatch, interruption
):
    pane, jobs, _window = mounted_analyzer
    callbacks = {}
    idle_add = GLib.idle_add
    source_remove = GLib.source_remove

    def capture(callback, *args, **kwargs):
        if "_materialize_tick" in callback.__qualname__:
            source = 1_000_000 + len(callbacks)
            callbacks[source] = callback
            return source
        return idle_add(callback, *args, **kwargs)

    def remove(source):
        return True if source in callbacks else source_remove(source)

    with monkeypatch.context() as delivery:
        delivery.setattr(GLib, "idle_add", capture)
        delivery.setattr(GLib, "source_remove", remove)
        pane.refresh_data()
        jobs[-1][1](overview(254, "old"))
        wait_until(lambda: bool(callbacks))
        stale = next(iter(callbacks.values()))
        if interruption == "game":
            pane.on_game_changed("other_game")
        elif interruption == "refresh":
            pane.refresh_data()
        else:
            pane._on_destroy()
        if interruption != "destroy":
            jobs[-1][1](overview(104, "new"))
        records = tuple(pane.row_model)
        widgets = tuple(record.widget for record in records)
        assert stale() is False
        if interruption == "destroy":
            queued = len(callbacks)
            pane._on_list_map()
            pane._after_viewport_paint(None)
            assert len(callbacks) == queued
        assert tuple(pane.row_model) == records
        assert tuple(record.widget for record in records) == widgets
        pane._cancel_materialization()
    if interruption != "destroy":
        pane._queue_viewport()
        wait_for_viewport(pane)
        assert pane.row_model.get_n_items() == 104
        assert all("new" in title for title in section_titles(pane, "required"))


@pytest.mark.parametrize("phase", ["publication", "after_paint"])
def test_native_materialization_failure_clears_partial_content_and_recovers(
    mounted_analyzer, monkeypatch, phase
):
    pane, jobs, _window = mounted_analyzer
    if phase == "publication":
        wait_until(lambda: pane.scrolled.get_height() > 0)
    else:
        monkeypatch.setattr(pane, "_prime_viewport", lambda records: True)
    factory = pane._create_missing_row
    toasts = MagicMock()
    monkeypatch.setattr(pane, "_show_toast", toasts)
    monkeypatch.setattr(
        pane, "_create_missing_row", MagicMock(side_effect=ValueError("invalid row data"))
    )
    pane.refresh_data()
    jobs[-1][1](overview(104))
    wait_until(lambda: pane.stack.get_visible_child_name() == "empty")
    assert pane.row_model.get_n_items() == pane.visible_model.get_n_items() == 0
    assert "invalid row data" in toasts.call_args.args[0]
    monkeypatch.setattr(pane, "_create_missing_row", factory)
    pane.refresh_data()
    jobs[-1][1](overview(104, "recovered"))
    wait_for_viewport(pane)
    assert pane.row_model.get_n_items() == 104
    assert any(record.widget is not None for record in pane.row_model)


def test_worker_thread_events_dispatch_to_main_thread_without_off_main_gtk_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Status, profile, and game events from worker threads must read GTK state only on main."""
    import threading

    from dunamodmanager.core.events import (
        GameSelected,
        ModStatusChanged,
        ProfileActivated,
        event_bus,
    )

    main_tid = threading.get_ident()
    observed_threads: list[int] = []

    class _StackSpy:
        def get_visible_child_name(self) -> str:
            observed_threads.append(threading.get_ident())
            return "list"

    window = MagicMock()
    window.current_game = "test_game"
    window.stack = _StackSpy()
    pane = DependencyAnalyzerPane(window=window, manager=MagicMock())
    monkeypatch.setattr(
        "dunamodmanager.gui.views.dependency_analyzer_pane.run_in_background",
        lambda *_a, **_kw: None,
    )
    try:

        def _emit_from_worker() -> None:
            event_bus.publish(
                ModStatusChanged(
                    game_id="test_game",
                    mod_uid="mod_1",
                    old_status="Enabled",
                    new_status="Disabled",
                )
            )
            event_bus.publish(ProfileActivated(game_id="test_game", profile_id="prof_2"))
            event_bus.publish(GameSelected(game_id="other_game"))

        worker = threading.Thread(target=_emit_from_worker)
        worker.start()
        worker.join(timeout=5.0)
        assert not worker.is_alive()
        # No GTK reads happened on the worker thread before main-loop dispatch.
        assert observed_threads == []

        wait_until(lambda: len(observed_threads) == 3)
        assert all(tid == main_tid for tid in observed_threads)
        assert pane.current_game == "other_game"
        assert pane._needs_game_refresh is True
    finally:
        pane._on_destroy()


def test_hidden_game_switch_releases_stale_data_and_models(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Switching games while DependencyAnalyzerPane is hidden clears stale models and payloads."""
    from dunamodmanager.core.events import GameSelected, event_bus

    window = MagicMock()
    window.current_game = "test_game_a"
    window.stack = MagicMock()
    window.stack.get_visible_child_name.return_value = "list"
    pane = DependencyAnalyzerPane(window=window, manager=MagicMock())
    monkeypatch.setattr(
        "dunamodmanager.gui.views.dependency_analyzer_pane.run_in_background",
        lambda *_a, **_kw: None,
    )
    try:
        pane._data = overview(60, "game_a")
        pane._render_items()
        assert pane.row_model.get_n_items() == 60
        assert pane.visible_model.get_n_items() > 0

        event_bus.publish(GameSelected(game_id="test_game_b"))
        wait_until(lambda: pane.current_game == "test_game_b")

        assert pane._data is None
        assert pane._rendered_data is None
        assert pane.row_model.get_n_items() == 0
        assert pane.visible_model.get_n_items() == 0
        assert pane._needs_game_refresh is True
    finally:
        pane._on_destroy()


def test_metric_card_buttons_render_without_outer_button_frame() -> None:
    """Metric card toggle wrappers must not add extra outer chrome around the card."""
    from dunamodmanager.gui.styles import apply_app_css

    apply_app_css()
    window = MagicMock()
    window.current_game = "test_game"
    window.stack = None
    pane = DependencyAnalyzerPane(window=window, manager=MagicMock())
    try:
        for key, card in pane._card_filters.items():
            button = pane._card_buttons[key]
            assert button.has_css_class("metric-card-button")
            _, btn_w, _, _ = button.measure(Gtk.Orientation.HORIZONTAL, -1)
            _, card_w, _, _ = card.measure(Gtk.Orientation.HORIZONTAL, -1)
            _, btn_h, _, _ = button.measure(Gtk.Orientation.VERTICAL, 320)
            _, card_h, _, _ = card.measure(Gtk.Orientation.VERTICAL, 320)
            assert btn_w == card_w
            assert btn_h == card_h
            assert not button.compute_expand(Gtk.Orientation.VERTICAL)
            assert not card.compute_expand(Gtk.Orientation.VERTICAL)
    finally:
        pane._on_destroy()
