from unittest.mock import MagicMock, patch

import pytest
from gi.repository import Gdk

from dunamodmanager.core.models import ModSourceType, ProviderModReference
from dunamodmanager.core.services.dependency.facade import DependencyService
from dunamodmanager.gui import symbolic_icons as icons
from dunamodmanager.gui.library_pane.filter_panel import FilterPanel
from dunamodmanager.gui.main_window import MainWindow, ModItem


@pytest.fixture
def mapped_filter_panel(monkeypatch):
    """Exercise controls as visible while the window fixture suppresses presentation."""
    monkeypatch.setattr(FilterPanel, "get_mapped", lambda self: True)


def test_main_window_reset_filters() -> None:
    mock_manager = MagicMock()
    mock_manager.get_known_games.return_value = ["Test Game"]
    mock_manager.get_local_mods.return_value = []

    with patch("dunamodmanager.gui.main_window.ModManager", return_value=mock_manager):
        win = MainWindow()
        win.filter_panel.active_category_filters.add("Visuals")
        win.filter_panel.active_author_filters.add("Modder")
        win.filter_panel.active_status_filters.add("Enabled")
        win.filter_panel.filter_multiple_versions = True
        win.filter_panel.filter_can_be_updated = True

        win._on_reset_filters_clicked()

        assert len(win.filter_panel.active_category_filters) == 0
        assert len(win.filter_panel.active_author_filters) == 0
        assert len(win.filter_panel.active_status_filters) == 0
        assert win.filter_panel.filter_multiple_versions is False
        assert win.filter_panel.filter_can_be_updated is False


def test_main_window_and_or_filter_mode() -> None:
    mock_manager = MagicMock()
    mock_manager.get_known_games.return_value = ["Test Game"]
    mock_manager.get_local_mods.return_value = []

    with patch("dunamodmanager.gui.main_window.ModManager", return_value=mock_manager):
        win = MainWindow()
        item1 = ModItem(
            mod_uid="27f9c579-86a8-52e2-a419-b6a1dde2e6f8",
            source="nexus",
            provider_mod_id="1",
            title="Car Mod",
            author="AuthorA",
            categories="Vehicles",
            status="Enabled",
        )
        item1._active_status = "Enabled"
        item2 = ModItem(
            mod_uid="7c38d926-28b5-5369-941e-1ccb751943be",
            source="nexus",
            provider_mod_id="2",
            title="Gun Mod",
            author="AuthorB",
            categories="Weapons",
            status="Disabled",
        )
        item2._active_status = "Disabled"

        # Faceted mode: AND between categories & authors, OR within items of same category
        win.filter_panel.active_category_filters.add("Vehicles")
        win.filter_panel.active_category_filters.add("Weapons")

        # OR within category group: both match
        assert win.filter_mod_func(item1) is True
        assert win.filter_mod_func(item2) is True

        # AND across facets: narrowing by author requires matching both category AND author
        win.filter_panel.active_author_filters.add("AuthorA")
        assert win.filter_mod_func(item1) is True  # Vehicles AND AuthorA
        assert win.filter_mod_func(item2) is False  # Weapons BUT AuthorB (fails author facet)

        item3 = ModItem(
            mod_uid="e0a08ab1-70df-5fbd-8d98-2cdea45fd1ae",
            source="nexus",
            provider_mod_id="3",
            title="Other Mod",
            author="AuthorC",
            categories="Visual",
        )
        assert win.filter_mod_func(item3) is False


@pytest.mark.usefixtures("mapped_filter_panel")
def test_main_window_filter_key_search() -> None:
    mock_manager = MagicMock()
    mock_manager.get_known_games.return_value = ["Test Game"]
    mock_manager.get_local_mods.return_value = []

    with patch("dunamodmanager.gui.main_window.ModManager", return_value=mock_manager):
        win = MainWindow()
        item1 = ModItem(
            mod_uid="27f9c579-86a8-52e2-a419-b6a1dde2e6f8",
            source="nexus",
            provider_mod_id="1",
            title="Mod One",
            author="ErenN7",
            categories="Vehicles",
        )
        item2 = ModItem(
            mod_uid="7c38d926-28b5-5369-941e-1ccb751943be",
            source="nexus",
            provider_mod_id="2",
            title="Mod Two",
            author="CyberModder",
            categories="Weapons",
        )
        win.list_store.append(item1)
        win.list_store.append(item2)
        win.filter_panel.build_filter_panel_content()

        # Test per-category search on authors
        authors_search = win.filter_panel.category_search_entries.get("authors")
        assert authors_search is not None
        authors_search.set_text("eren")
        authors_search.emit("search-changed")
        # Ensure author filter rows were populated and visibility filtered
        author_rows = [
            (row, text)
            for row, text, expander in win.filter_panel._filter_item_rows
            if expander.get_label() == "Authors"
        ]
        assert len(author_rows) == 2
        for row, text in author_rows:
            if "eren" in text:
                assert row.get_visible() is True
            else:
                assert row.get_visible() is False

        # Test global on_filter_key_search_changed
        win.filter_panel.on_filter_key_search_changed("weapons")
        for row, text, expander in win.filter_panel._filter_item_rows:
            if "weapons" in text:
                assert row.get_visible() is True
                assert expander.get_expanded() is True
            else:
                assert row.get_visible() is False
        win.close()


@pytest.mark.usefixtures("mapped_filter_panel")
def test_main_window_expand_collapse_all_filters() -> None:
    from gi.repository import Gtk

    mock_manager = MagicMock()
    mock_manager.get_known_games.return_value = ["Test Game"]
    mock_manager.get_local_mods.return_value = []

    with patch("dunamodmanager.gui.main_window.ModManager", return_value=mock_manager):
        win = MainWindow()
        win.filter_panel.build_filter_panel_content()

        # Status is expanded by default
        status_exp = next(
            (e for e in win.filter_panel._filter_expanders if e.get_label() == "Status"), None
        )
        assert status_exp is not None and status_exp.get_expanded() is True

        # First click: since Status is expanded, toggle collapses all
        win.filter_panel.filter_expand_all_btn.emit("clicked")
        assert all(not exp.get_expanded() for exp in win.filter_panel._filter_expanders)
        child = win.filter_panel.filter_expand_all_btn.get_child()
        assert isinstance(child, Gtk.Image)
        assert child.get_icon_name() == icons.EXPAND_ALL_FILTERS

        # Second click: expands all
        win.filter_panel.filter_expand_all_btn.emit("clicked")
        assert all(exp.get_expanded() for exp in win.filter_panel._filter_expanders)
        child = win.filter_panel.filter_expand_all_btn.get_child()
        assert isinstance(child, Gtk.Image)
        assert child.get_icon_name() == icons.COLLAPSE_ALL_FILTERS


def test_main_window_hide_show_filters() -> None:
    mock_manager = MagicMock()
    mock_manager.get_known_games.return_value = ["Test Game"]
    mock_manager.get_local_mods.return_value = []

    with patch("dunamodmanager.gui.main_window.ModManager", return_value=mock_manager):
        win = MainWindow()
        try:
            win.stack.set_visible_child_name("list")
            controller = MagicMock()
            modifiers = Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.SHIFT_MASK

            assert win._on_key_pressed(controller, Gdk.KEY_f, 0, modifiers)
            assert win.right_stack.get_visible_child_name() == "filters"
            assert win.right_pane_container.get_visible()

            assert win._on_key_pressed(controller, Gdk.KEY_f, 0, modifiers)
            assert win.right_stack.get_visible_child_name() == "details"
            assert win.right_pane_container.get_visible()

            win.sidebar_toggle_btn.emit("clicked")
            assert win._on_key_pressed(controller, Gdk.KEY_f, 0, modifiers)
            assert win.right_stack.get_visible_child_name() == "filters"
            assert win.right_pane_container.get_visible()

            assert win._on_key_pressed(controller, Gdk.KEY_f, 0, modifiers)
            assert not win.right_pane_container.get_visible()
        finally:
            win.destroy()


@pytest.mark.usefixtures("mapped_filter_panel")
def test_main_window_status_filters_contain_all_standard_statuses() -> None:
    """Status filters include Disabled, Enabled, and Downloaded."""
    mock_manager = MagicMock()
    mock_manager.get_known_games.return_value = ["Test Game"]
    mock_manager.get_local_mods.return_value = []

    with patch("dunamodmanager.gui.main_window.ModManager", return_value=mock_manager):
        win = MainWindow()
        item1 = ModItem(
            mod_uid="27f9c579-86a8-52e2-a419-b6a1dde2e6f8",
            source="nexus",
            provider_mod_id="1",
            title="Mod",
            author="Author",
            status="Enabled",
        )
        item1._active_status = "Enabled"
        win.list_store.append(item1)
        win.filter_panel.build_filter_panel_content()

        filter_labels = [text for _row, text, _expander in win.filter_panel._filter_item_rows]
        assert "disabled" in filter_labels
        assert "enabled" in filter_labels
        assert "downloaded" in filter_labels


def test_filter_mod_func_show_hidden_tags_toggle() -> None:
    """Test that show_hidden_tags toggle dynamically includes/excludes mods with hidden tags."""
    from dunamodmanager.gui.main_window import MainWindow
    from dunamodmanager.gui.models import ModItem

    mock_manager = MagicMock()
    mock_manager.get_known_games.return_value = ["Test Game"]
    mock_manager.get_local_mods.return_value = []

    with patch("dunamodmanager.gui.main_window.ModManager", return_value=mock_manager):
        win = MainWindow()

    normal_item = ModItem(
        mod_uid="27f9c579-86a8-52e2-a419-b6a1dde2e6f8",
        source="nexus",
        provider_mod_id="1",
        title="Normal Mod",
    )
    hidden_item = ModItem(
        mod_uid="7c38d926-28b5-5369-941e-1ccb751943be",
        source="nexus",
        provider_mod_id="2",
        title="Hidden Tag Mod",
    )
    hidden_item.user_tags = [{"name": "Spoiler", "is_hidden": True}]

    # 1. Default: show_hidden_tags is False
    win.filter_panel.show_hidden_tags = False
    win.filter_panel.active_tag_filters = set()
    assert win.filter_mod_func(normal_item) is True
    assert win.filter_mod_func(hidden_item) is False

    # 2. When show_hidden_tags is True: hidden mods are included in the mod list
    win.filter_panel.show_hidden_tags = True
    assert win.filter_mod_func(normal_item) is True
    assert win.filter_mod_func(hidden_item) is True

    # 3. When specific hidden tag is explicitly selected in active filters
    win.filter_panel.show_hidden_tags = False
    win.filter_panel.active_tag_filters = {"Spoiler"}
    assert win.filter_mod_func(hidden_item) is True


@pytest.mark.usefixtures("mapped_filter_panel")
def test_main_window_filter_panel_mod_count_header() -> None:
    mock_manager = MagicMock()
    mock_manager.get_known_games.return_value = ["Test Game"]
    mock_manager.get_local_mods.return_value = []

    with patch("dunamodmanager.gui.main_window.ModManager", return_value=mock_manager):
        win = MainWindow()
        item1 = ModItem(
            mod_uid="27f9c579-86a8-52e2-a419-b6a1dde2e6f8",
            source="nexus",
            provider_mod_id="1",
            title="Mod One",
            status="Enabled",
        )
        item1._active_status = "Enabled"
        item2 = ModItem(
            mod_uid="7c38d926-28b5-5369-941e-1ccb751943be",
            source="nexus",
            provider_mod_id="2",
            title="Mod Two",
            status="Disabled",
        )
        item2._active_status = "Disabled"
        win.list_store.append(item1)
        win.list_store.append(item2)
        win.filter_panel.build_filter_panel_content()

        assert "Showing all 2 mods" in win.filter_panel.mod_count_lbl.get_text()

        # Apply a status filter
        win.filter_panel.active_status_filters.add("Enabled")
        win.filter.changed(0)
        win.filter_panel.update_mod_count_header()
        assert "Showing 1 of 2 mods" in win.filter_panel.mod_count_lbl.get_text()


@pytest.mark.usefixtures("mapped_filter_panel")
def test_main_window_dependency_filtering(monkeypatch) -> None:
    def run_immediately(task, on_success, on_error):
        try:
            result = task()
        except Exception as error:
            on_error(error)
        else:
            on_success(result)

    monkeypatch.setattr(
        "dunamodmanager.gui.library_pane.filter_panel.run_in_background", run_immediately
    )
    mock_manager = MagicMock()
    mock_manager.get_known_games.return_value = ["Test Game"]
    mock_manager.get_local_mods.return_value = []
    mock_manager.get_tags.return_value = []
    mock_manager.get_dependents_for_mods_batch.return_value = {
        "c1eadddb-e1c2-5adf-9f58-198d45560e11": [
            {"mod_uid": "69ef0155-d7ae-5917-91a6-5575e802eac4", "title": "Dependent Mod"}
        ]
    }

    with patch("dunamodmanager.gui.main_window.ModManager", return_value=mock_manager):
        win = MainWindow()
        framework = ModItem(
            mod_uid="c1eadddb-e1c2-5adf-9f58-198d45560e11",
            source="nexus",
            provider_mod_id="100",
            title="Test Script Extender",
            mod_tier="core_engine",
        )
        dependent = ModItem(
            mod_uid="69ef0155-d7ae-5917-91a6-5575e802eac4",
            source="nexus",
            provider_mod_id="200",
            title="Dependent Mod",
        )
        unrelated = ModItem(
            mod_uid="999ffa3d-a076-544c-9cbb-8636320d0c9e",
            source="nexus",
            provider_mod_id="300",
            title="Standalone Textures",
        )

        win.list_store.append(framework)
        win.list_store.append(dependent)
        win.list_store.append(unrelated)
        win.filter_panel.build_filter_panel_content()

        # Dependencies search entry exists
        dep_search = win.filter_panel.dep_search_entry
        assert dep_search is not None
        dep_search.set_text("Engine")

        # Set dependency filter for mod 100 (include dependents)
        win.filter_panel.set_dependency_filter(
            "c1eadddb-e1c2-5adf-9f58-198d45560e11", item=framework, include=True
        )
        assert win.filter_mod_func(dependent) is True
        assert win.filter_mod_func(unrelated) is False

        # Exclude dependents of mod 100
        win.filter_panel.set_dependency_filter(
            "c1eadddb-e1c2-5adf-9f58-198d45560e11", item=framework, include=False
        )
        assert win.filter_mod_func(dependent) is False
        assert win.filter_mod_func(unrelated) is True

        # Clear dependency filters
        win.filter_panel.clear_dependency_filters()
        assert win.filter_mod_func(dependent) is True
        assert win.filter_mod_func(unrelated) is True


def test_dependents_filter_follows_replacement_aliases(monkeypatch, isolated_db, test_plugin):
    monkeypatch.setattr(
        "dunamodmanager.gui.library_pane.filter_panel.run_in_background",
        lambda task, on_success, _on_error: on_success(task()),
    )
    game = test_plugin.domain_name
    db = isolated_db
    service = DependencyService(db)
    original, replacer, alternate, inherited, direct, scoped, overridden = [
        db.identities.get_or_create(ProviderModReference(game, ModSourceType.NEXUS, str(i))).mod_uid
        for i in range(1, 8)
    ]
    for uid in (inherited, scoped, overridden):
        db.save_mod_requirements(game, uid, [{"req_mod_uid": original}])
    db.save_mod_requirements(game, direct, [{"req_mod_uid": replacer}])
    service.set_dependency_alias(game, original, replacer)
    for uid in (scoped, overridden):
        service.set_dependency_alias(game, original, alternate, is_global=False, scoped_mod_uid=uid)
    service.set_requirement_override(game, overridden, original, replacement_mod_uid=replacer)

    manager = MagicMock()
    manager.get_known_games.return_value = [test_plugin.game_id]
    manager.get_local_mods.return_value = []
    manager.get_tags.return_value = []
    manager.get_dependents_for_mods_batch.side_effect = service.get_dependents_for_mods_batch

    with patch("dunamodmanager.gui.main_window.ModManager", return_value=manager):
        win = MainWindow()
        items = {
            uid: ModItem(mod_uid=uid, title=title)
            for uid, title in (
                (replacer, "Replacement"),
                (alternate, "Scoped replacement"),
                (inherited, "Inherited dependent"),
                (direct, "Direct dependent"),
                (scoped, "Scoped dependent"),
                (overridden, "Overridden dependent"),
            )
        }
        win.list_store.splice(0, 0, list(items.values()))
        win.filter_panel.refresh_filter_ids()

        def visible_mods():
            return {
                win.filter_model.get_item(index).mod_uid
                for index in range(win.filter_model.get_n_items())
            }

        win.set_dependents_filter(items[replacer])
        assert visible_mods() == {inherited, direct, overridden}

        service.remove_dependency_alias(game, original)
        win.filter_panel.refresh_filter_ids()
        assert visible_mods() == {direct, overridden}

        win.filter_panel.clear_dependency_filters()
        win.set_dependents_filter(items[alternate])
        assert visible_mods() == {scoped}


def test_main_window_maintenance_and_version_filters() -> None:
    mock_manager = MagicMock()
    mock_manager.get_known_games.return_value = ["Test Game"]
    mock_manager.get_local_mods.return_value = []

    with patch("dunamodmanager.gui.main_window.ModManager", return_value=mock_manager):
        win = MainWindow()
        item_update = ModItem(
            mod_uid="27f9c579-86a8-52e2-a419-b6a1dde2e6f8",
            source="nexus",
            provider_mod_id="1",
            title="Mod Update",
            is_outdated=True,
        )
        item_update._active_is_outdated = True
        item_multiver = ModItem(
            mod_uid="7c38d926-28b5-5369-941e-1ccb751943be",
            source="nexus",
            provider_mod_id="2",
            title="Mod MultiVer",
        )
        item_multiver.files = ["v1.zip", "v2.zip"]
        item_needs_repair = ModItem(
            mod_uid="e0a08ab1-70df-5fbd-8d98-2cdea45fd1ae",
            source="nexus",
            provider_mod_id="3",
            title="Mod Broken",
            needs_repair=True,
        )
        item_clean = ModItem(
            mod_uid="419e22d7-4ded-5f23-bb7a-f5fdedcd89a6",
            source="nexus",
            provider_mod_id="4",
            title="Clean Mod",
        )

        # Versions: Updates Available
        win.filter_panel.filter_can_be_updated = True
        assert win.filter_mod_func(item_update) is True
        assert win.filter_mod_func(item_clean) is False
        win.filter_panel.filter_can_be_updated = False

        # Versions: Multiple Versions
        win.filter_panel.filter_multiple_versions = True
        assert win.filter_mod_func(item_multiver) is True
        assert win.filter_mod_func(item_clean) is False
        win.filter_panel.filter_multiple_versions = False

        # Maintenance: Needs Repair
        win.filter_panel.filter_needs_repair = True
        assert win.filter_mod_func(item_needs_repair) is True
        assert win.filter_mod_func(item_clean) is False
        win.filter_panel.filter_needs_repair = False


def test_main_window_bisection_scoping_status_filter_preservation() -> None:
    """Test entering and exiting bisection scoping mode preserves user status filters."""
    mock_manager = MagicMock()
    mock_manager.get_known_games.return_value = ["Test Game"]
    mock_manager.get_local_mods.return_value = []
    mock_manager.get_all_mod_tags.return_value = {}

    with patch("dunamodmanager.gui.main_window.ModManager", return_value=mock_manager):
        win = MainWindow()
        # Set custom status filters
        win.filter_panel.active_status_filters = {"Disabled", "Downloaded"}
        win.filter_panel.excluded_status_filters = {"Enabled"}

        # Enter scoping mode
        win.enter_bisection_scoping_mode("test_game")

        assert win.filter_panel.is_scoping_mode is True
        # Status filter automatically switched to Enabled only
        assert win.filter_panel.active_status_filters == {"Enabled"}
        assert len(win.filter_panel.excluded_status_filters) == 0

        # Simulate user adding a troubleshooting filter while in scoping mode
        win.filter_panel.active_troubleshooting_filters.add("Pinned (Always Include)")

        # Exit scoping mode
        win.exit_bisection_scoping_mode()

        assert win.filter_panel.is_scoping_mode is False
        # Troubleshooting filters cleared
        assert len(win.filter_panel.active_troubleshooting_filters) == 0
        assert len(win.filter_panel.excluded_troubleshooting_filters) == 0
        # Preserved status filters restored
        assert win.filter_panel.active_status_filters == {"Disabled", "Downloaded"}
        assert win.filter_panel.excluded_status_filters == {"Enabled"}


pytestmark = pytest.mark.usefixtures("test_plugin")
