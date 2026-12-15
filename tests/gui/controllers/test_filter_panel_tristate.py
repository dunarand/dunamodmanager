"""Unit tests for tri-state (Include, Exclude, Neutral) filter functionality in FilterPanel."""

from unittest.mock import MagicMock, patch

import gi
import pytest

gi.require_version("Gtk", "4.0")
from gi.repository import Gtk  # noqa: E402 # type: ignore

from dunamodmanager.gui.library_pane.filter_panel import FilterPanel  # noqa: E402


class _DummyModItem:
    def __init__(
        self,
        mod_uid: str,
        categories: str = "Gameplay",
        author: str = "ModderA",
        active_status: str = "Enabled",
        needs_repair: bool = False,
        user_tags: list[dict[str, str]] | None = None,
        files: list[dict[str, str]] | None = None,
        is_outdated: bool = False,
        title: str = "",
        active_file_name: str = "",
        search_index: str = "",
    ) -> None:
        self.mod_uid = mod_uid
        self.categories = categories
        self.author = author
        self.active_status = active_status
        self.needs_repair = needs_repair
        self.user_tags = user_tags or []
        self.files = files or [{"file_id": "1"}]
        self.is_outdated = is_outdated
        self.title = title
        self.active_file_name = active_file_name
        self.search_index = search_index


@pytest.fixture
def filter_panel():
    mock_window = MagicMock()
    mock_window._search_query = ""
    mock_window.filter = None
    return FilterPanel(window=mock_window)


def test_tristate_set_checkbox_cycle(filter_panel):
    """Test that a set-bound checkbutton cycles: Neutral -> Include -> Exclude -> Neutral."""
    check = Gtk.CheckButton()
    active_set: set[str] = set()
    excluded_set: set[str] = set()
    val = "Gameplay"

    filter_panel._bind_tristate_set_checkbox(
        check,
        val,
        active_set,
        excluded_set,
        base_tooltip="Gameplay category",
    )

    # Initial (Neutral)
    assert not check.get_active()
    assert not check.get_inconsistent()
    assert not check.has_css_class("filter-excluded")
    assert val not in active_set
    assert val not in excluded_set

    # 1st Click -> Include
    check.emit("activate")
    assert check.get_active()
    assert not check.get_inconsistent()
    assert not check.has_css_class("filter-excluded")
    assert val in active_set
    assert val not in excluded_set
    assert "[Included]" in check.get_tooltip_text()

    # 2nd Click -> Exclude
    check.emit("activate")
    assert not check.get_active()
    assert check.get_inconsistent()
    assert check.has_css_class("filter-excluded")
    assert val not in active_set
    assert val in excluded_set
    assert "[Excluded]" in check.get_tooltip_text()

    # 3rd Click -> Neutral
    check.emit("activate")
    assert not check.get_active()
    assert not check.get_inconsistent()
    assert not check.has_css_class("filter-excluded")
    assert val not in active_set
    assert val not in excluded_set

    # 4th Click -> Cycles back to Include
    check.emit("activate")
    assert check.get_active()
    assert not check.get_inconsistent()
    assert val in active_set


def test_tristate_set_checkbox_right_click_cycle(filter_panel):
    """Test that right-clicking a set-bound checkbutton cycles in reverse:
    Neutral -> Exclude -> Include -> Neutral.
    """
    check = Gtk.CheckButton()
    active_set: set[str] = set()
    excluded_set: set[str] = set()
    val = "Gameplay"

    filter_panel._bind_tristate_set_checkbox(
        check,
        val,
        active_set,
        excluded_set,
        base_tooltip="Gameplay category",
    )

    controller = None
    list_model = check.observe_controllers()
    for i in range(list_model.get_n_items()):
        c = list_model.get_item(i)
        if isinstance(c, Gtk.GestureClick):
            controller = c
            break
    assert controller is not None

    # Initial: Neutral
    assert val not in active_set and val not in excluded_set

    # 1st Right-click -> Exclude
    with patch.object(controller, "get_current_button", return_value=3):
        controller.emit("pressed", 1, 0.0, 0.0)
    assert not check.get_active()
    assert check.get_inconsistent()
    assert val in excluded_set
    assert val not in active_set
    assert "[Excluded]" in check.get_tooltip_text()

    # 2nd Right-click -> Include
    with patch.object(controller, "get_current_button", return_value=3):
        controller.emit("pressed", 1, 0.0, 0.0)
    assert check.get_active()
    assert not check.get_inconsistent()
    assert val in active_set
    assert val not in excluded_set
    assert "[Included]" in check.get_tooltip_text()

    # 3rd Right-click -> Neutral
    with patch.object(controller, "get_current_button", return_value=3):
        controller.emit("pressed", 1, 0.0, 0.0)
    assert not check.get_active()
    assert not check.get_inconsistent()
    assert val not in active_set
    assert val not in excluded_set


def test_tristate_property_checkbox_cycle(filter_panel):
    """Test that a property-bound checkbutton cycles: Neutral -> Include -> Exclude -> Neutral."""
    check = Gtk.CheckButton()
    inc_flag = False
    exc_flag = False

    def get_states():
        return (inc_flag, exc_flag)

    def set_states(i, e):
        nonlocal inc_flag, exc_flag
        inc_flag = i
        exc_flag = e

    filter_panel._bind_tristate_property_checkbox(
        check,
        get_states,
        set_states,
        base_tooltip="Updates available",
    )

    # Initial state
    assert not check.get_active()
    assert not check.get_inconsistent()
    assert not inc_flag
    assert not exc_flag

    # 1st Click -> Include
    check.emit("activate")
    assert check.get_active()
    assert not check.get_inconsistent()
    assert not check.has_css_class("filter-excluded")
    assert inc_flag is True
    assert exc_flag is False

    # 2nd Click -> Exclude
    check.emit("activate")
    assert not check.get_active()
    assert check.get_inconsistent()
    assert check.has_css_class("filter-excluded")
    assert inc_flag is False
    assert exc_flag is True

    # 3rd Click -> Neutral
    check.emit("activate")
    assert not check.get_active()
    assert not check.get_inconsistent()
    assert not check.has_css_class("filter-excluded")
    assert inc_flag is False
    assert exc_flag is False


def test_filter_mod_func_text_search(filter_panel):
    """Test that search query filters items by title, author, mod_uid, and categories."""
    item1 = _DummyModItem(
        mod_uid="08a14791-9e48-57c1-98f4-efb2b6df2c25", categories="Visuals", author="Alice"
    )
    item1.title = "Test Script Extender"
    item1.active_file_name = "framework.zip"
    item1.search_index = "test script extender 101 alice framework.zip visuals"

    item2 = _DummyModItem(
        mod_uid="f91bd76e-ebf1-52d2-b4a3-6e16cdd22b07", categories="Audio", author="Bob"
    )
    item2.title = "Radio Extender"
    item2.active_file_name = "radio.zip"
    item2.search_index = "radio extender f91bd76e-ebf1-52d2-b4a3-6e16cdd22b07 bob radio.zip audio"

    # No search query matches both
    filter_panel.window._search_query = ""
    assert filter_panel.filter_mod_func(item1) is True
    assert filter_panel.filter_mod_func(item2) is True

    # Search by title
    filter_panel.window._search_query = "script"
    assert filter_panel.filter_mod_func(item1) is True
    assert filter_panel.filter_mod_func(item2) is False

    # Search by mod_uid
    filter_panel.window._search_query = "f91bd76e-ebf1-52d2-b4a3-6e16cdd22b07"
    assert filter_panel.filter_mod_func(item1) is False
    assert filter_panel.filter_mod_func(item2) is True

    # Search by author
    filter_panel.window._search_query = "alice"
    assert filter_panel.filter_mod_func(item1) is True
    assert filter_panel.filter_mod_func(item2) is False


def test_tristate_property_checkbox_right_click_cycle(filter_panel):
    """Test that right-clicking a property-bound checkbutton cycles in reverse:
    Neutral -> Exclude -> Include -> Neutral.
    """
    check = Gtk.CheckButton()
    inc_flag = False
    exc_flag = False

    def get_states():
        return (inc_flag, exc_flag)

    def set_states(i, e):
        nonlocal inc_flag, exc_flag
        inc_flag = i
        exc_flag = e

    filter_panel._bind_tristate_property_checkbox(
        check,
        get_states,
        set_states,
        base_tooltip="Updates available",
    )

    controller = None
    list_model = check.observe_controllers()
    for i in range(list_model.get_n_items()):
        c = list_model.get_item(i)
        if isinstance(c, Gtk.GestureClick):
            controller = c
            break
    assert controller is not None

    # Initial state
    assert inc_flag is False and exc_flag is False

    # 1st Right-click -> Exclude
    with patch.object(controller, "get_current_button", return_value=3):
        controller.emit("pressed", 1, 0.0, 0.0)
    assert not check.get_active()
    assert check.get_inconsistent()
    assert inc_flag is False
    assert exc_flag is True
    assert "[Excluded]" in check.get_tooltip_text()

    # 2nd Right-click -> Include
    with patch.object(controller, "get_current_button", return_value=3):
        controller.emit("pressed", 1, 0.0, 0.0)
    assert check.get_active()
    assert not check.get_inconsistent()
    assert inc_flag is True
    assert exc_flag is False
    assert "[Included]" in check.get_tooltip_text()

    # 3rd Right-click -> Neutral
    with patch.object(controller, "get_current_button", return_value=3):
        controller.emit("pressed", 1, 0.0, 0.0)
    assert not check.get_active()
    assert not check.get_inconsistent()
    assert inc_flag is False
    assert exc_flag is False


def test_filter_mod_func_category_exclusion(filter_panel):
    """Test category exclusion filtering logic."""
    mod_gameplay = _DummyModItem("1", categories="Gameplay")
    mod_visuals = _DummyModItem("2", categories="Visuals")
    mod_audio = _DummyModItem("3", categories="Audio")

    # When no filters are active, all mods pass
    assert filter_panel.filter_mod_func(mod_gameplay) is True
    assert filter_panel.filter_mod_func(mod_visuals) is True
    assert filter_panel.filter_mod_func(mod_audio) is True

    # Exclude Gameplay only
    filter_panel.excluded_category_filters.add("Gameplay")
    assert filter_panel.has_active_filters is True
    assert filter_panel.filter_mod_func(mod_gameplay) is False
    assert filter_panel.filter_mod_func(mod_visuals) is True
    assert filter_panel.filter_mod_func(mod_audio) is True

    # Exclude Visuals as well
    filter_panel.excluded_category_filters.add("Visuals")
    assert filter_panel.filter_mod_func(mod_gameplay) is False
    assert filter_panel.filter_mod_func(mod_visuals) is False
    assert filter_panel.filter_mod_func(mod_audio) is True


def test_filter_mod_func_mixed_inclusion_and_exclusion(filter_panel):
    """Test combination of inclusion and exclusion filters."""
    mod1 = _DummyModItem("1", categories="Gameplay", author="AuthorX")
    mod2 = _DummyModItem("2", categories="Gameplay", author="AuthorY")
    mod3 = _DummyModItem("3", categories="Visuals", author="AuthorX")

    # Include Gameplay category
    filter_panel.active_category_filters.add("Gameplay")
    assert filter_panel.filter_mod_func(mod1) is True
    assert filter_panel.filter_mod_func(mod2) is True
    assert filter_panel.filter_mod_func(mod3) is False

    # Also Exclude AuthorX (blacklist veto should override inclusion)
    filter_panel.excluded_author_filters.add("AuthorX")
    assert filter_panel.filter_mod_func(mod1) is False  # Gameplay, but author is excluded!
    assert filter_panel.filter_mod_func(mod2) is True  # Gameplay, and author is NOT excluded
    assert (
        filter_panel.filter_mod_func(mod3) is False
    )  # Not in included categories, plus excluded author


def test_filter_mod_func_status_and_tag_exclusion(filter_panel):
    """Test exclusion by status and user tags."""
    mod_normal = _DummyModItem("1", active_status="Enabled", user_tags=[{"name": "Verified"}])
    mod_disabled = _DummyModItem("2", active_status="Disabled", user_tags=[{"name": "NSFW"}])
    mod_broken = _DummyModItem("3", active_status="Enabled", needs_repair=True)

    # Exclude Disabled status
    filter_panel.excluded_status_filters.add("Disabled")
    assert filter_panel.filter_mod_func(mod_normal) is True
    assert filter_panel.filter_mod_func(mod_disabled) is False
    assert filter_panel.filter_mod_func(mod_broken) is True

    # Exclude Needs Repair
    filter_panel.excluded_status_filters.add("Needs Repair")
    assert filter_panel.filter_mod_func(mod_broken) is False

    # Exclude NSFW tag
    filter_panel.excluded_tag_filters.add("NSFW")
    assert filter_panel.filter_mod_func(mod_normal) is True
    assert filter_panel.filter_mod_func(mod_disabled) is False


def test_filter_mod_func_properties_exclusion(filter_panel):
    """Test exclusion on boolean property filters."""
    filter_panel._cached_core_ids = {"100"}
    filter_panel._cached_utility_ids = {"200"}
    filter_panel._cached_unsatisfied_ids = {"300"}

    mod_core = _DummyModItem("100")
    mod_util = _DummyModItem("200")
    mod_unsat = _DummyModItem("300")
    mod_multi_ver = _DummyModItem("400", files=[{"file_id": "1"}, {"file_id": "2"}])
    mod_outdated = _DummyModItem("500", is_outdated=True)
    mod_plain = _DummyModItem("600")

    # Exclude core mods
    filter_panel.exclude_core_mods = True
    assert filter_panel.filter_mod_func(mod_core) is False
    assert filter_panel.filter_mod_func(mod_plain) is True
    filter_panel.exclude_core_mods = False

    # Exclude utility mods
    filter_panel.exclude_utility_mods = True
    assert filter_panel.filter_mod_func(mod_util) is False
    assert filter_panel.filter_mod_func(mod_plain) is True
    filter_panel.exclude_utility_mods = False

    # Exclude missing dependencies
    filter_panel.exclude_unsatisfied_deps = True
    assert filter_panel.filter_mod_func(mod_unsat) is False
    assert filter_panel.filter_mod_func(mod_plain) is True
    filter_panel.exclude_unsatisfied_deps = False

    # Exclude multiple versions
    filter_panel.exclude_multiple_versions = True
    assert filter_panel.filter_mod_func(mod_multi_ver) is False
    assert filter_panel.filter_mod_func(mod_plain) is True
    filter_panel.exclude_multiple_versions = False

    # Exclude updates available
    filter_panel.exclude_can_be_updated = True
    assert filter_panel.filter_mod_func(mod_outdated) is False
    assert filter_panel.filter_mod_func(mod_plain) is True
    filter_panel.exclude_can_be_updated = False


def test_reset_filters_clears_exclusions(filter_panel):
    """Test that reset_filters cleans up all inclusions and exclusions."""
    filter_panel.active_category_filters.add("Gameplay")
    filter_panel.excluded_category_filters.add("Visuals")
    filter_panel.active_author_filters.add("AuthorA")
    filter_panel.excluded_author_filters.add("AuthorB")
    filter_panel.active_status_filters.add("Enabled")
    filter_panel.excluded_status_filters.add("Disabled")
    filter_panel.active_tag_filters.add("TagA")
    filter_panel.excluded_tag_filters.add("TagB")
    filter_panel.filter_can_be_updated = True
    filter_panel.exclude_can_be_updated = True
    filter_panel.filter_multiple_versions = True
    filter_panel.exclude_multiple_versions = True
    filter_panel.filter_core_mods = True
    filter_panel.exclude_core_mods = True
    filter_panel.filter_utility_mods = True
    filter_panel.exclude_utility_mods = True
    filter_panel.filter_unsatisfied_deps = True
    filter_panel.exclude_unsatisfied_deps = True

    assert filter_panel.has_active_filters is True

    filter_panel.reset_filters()

    assert len(filter_panel.active_category_filters) == 0
    assert len(filter_panel.excluded_category_filters) == 0
    assert len(filter_panel.active_author_filters) == 0
    assert len(filter_panel.excluded_author_filters) == 0
    assert len(filter_panel.active_status_filters) == 0
    assert len(filter_panel.excluded_status_filters) == 0
    assert len(filter_panel.active_tag_filters) == 0
    assert len(filter_panel.excluded_tag_filters) == 0
    assert filter_panel.filter_can_be_updated is False
    assert filter_panel.exclude_can_be_updated is False
    assert filter_panel.filter_multiple_versions is False
    assert filter_panel.exclude_multiple_versions is False
    assert filter_panel.filter_core_mods is False
    assert filter_panel.exclude_core_mods is False
    assert filter_panel.filter_utility_mods is False
    assert filter_panel.exclude_utility_mods is False
    assert filter_panel.filter_unsatisfied_deps is False
    assert filter_panel.exclude_unsatisfied_deps is False
    assert filter_panel.has_active_filters is False


def test_faceted_and_across_categories_and_or_within_categories(filter_panel):
    """Test faceted logic:

    - AND between different filter categories (Status AND Category AND Properties).
    - OR between items in the same filter category (Gameplay OR Vehicles).
    - NOT on exclusions: ((Gameplay OR Vehicles) AND NOT Utility).
    """
    filter_panel._cached_core_ids = {"10", "20", "30", "40"}

    # 1. Enabled, Gameplay, Core
    mod_egc = _DummyModItem("10", categories="Gameplay", active_status="Enabled")
    # 2. Enabled, Vehicles, Core
    mod_evc = _DummyModItem("20", categories="Vehicles", active_status="Enabled")
    # 3. Enabled, Utility, Core
    mod_euc = _DummyModItem("30", categories="Utility", active_status="Enabled")
    # 4. Disabled, Gameplay, Core
    mod_dgc = _DummyModItem("40", categories="Gameplay", active_status="Disabled")
    # 5. Enabled, Gameplay, Standard (not Core)
    mod_egs = _DummyModItem("99", categories="Gameplay", active_status="Enabled")

    # Step 1: Select Status=Enabled, Categories={Gameplay, Vehicles}, Properties=Core
    # Expected: Enabled AND (Gameplay OR Vehicles) AND Core
    filter_panel.active_status_filters.add("Enabled")
    filter_panel.active_category_filters.add("Gameplay")
    filter_panel.active_category_filters.add("Vehicles")
    filter_panel.filter_core_mods = True

    assert filter_panel.filter_mod_func(mod_egc) is True  # Enabled AND Gameplay AND Core -> True
    assert filter_panel.filter_mod_func(mod_evc) is True  # Enabled AND Vehicles AND Core -> True
    assert (
        filter_panel.filter_mod_func(mod_euc) is False
    )  # Utility not in {Gameplay, Vehicles} -> False
    assert filter_panel.filter_mod_func(mod_dgc) is False  # Disabled != Enabled -> False
    assert filter_panel.filter_mod_func(mod_egs) is False  # Standard != Core -> False

    # Step 2: Now also exclude "Utility" from Categories
    # Expected: Enabled AND ((Gameplay OR Vehicles) AND NOT Utility) AND Core
    filter_panel.excluded_category_filters.add("Utility")
    assert filter_panel.filter_mod_func(mod_egc) is True
    assert filter_panel.filter_mod_func(mod_evc) is True
    assert filter_panel.filter_mod_func(mod_euc) is False

    # If "Gameplay" itself is also excluded:
    filter_panel.excluded_category_filters.add("Gameplay")
    # Gameplay is excluded -> mod_egc is False, while mod_evc (Vehicles) remains True!
    assert filter_panel.filter_mod_func(mod_egc) is False
    assert filter_panel.filter_mod_func(mod_evc) is True


def test_troubleshooting_filters_matching(filter_panel):
    """Test filtering by troubleshooting internal tags (Pinned, Excluded, Save Prerequisites)."""
    from dunamodmanager.core.troubleshooting.constants import (
        TAG_ALWAYS_INCLUDE,
        TAG_NEVER_INCLUDE,
        TAG_SAVE_PREREQ,
        TS_FILTER_EXCLUDED,
        TS_FILTER_PINNED,
        TS_FILTER_SAVE_PREREQ,
    )

    mod_pinned = _DummyModItem("1", user_tags=[{"name": TAG_ALWAYS_INCLUDE}])
    mod_excluded = _DummyModItem("2", user_tags=[{"tag_id": TAG_NEVER_INCLUDE}])
    mod_save_prereq = _DummyModItem("3", user_tags=[{"name": TAG_SAVE_PREREQ}])
    mod_plain = _DummyModItem("4", user_tags=[{"name": "Visuals"}])

    # No filters active -> all match
    assert filter_panel.filter_mod_func(mod_pinned) is True
    assert filter_panel.filter_mod_func(mod_excluded) is True
    assert filter_panel.filter_mod_func(mod_save_prereq) is True
    assert filter_panel.filter_mod_func(mod_plain) is True

    # Active Pinned filter
    filter_panel.active_troubleshooting_filters.add(TS_FILTER_PINNED)
    assert filter_panel.filter_mod_func(mod_pinned) is True
    assert filter_panel.filter_mod_func(mod_excluded) is False
    assert filter_panel.filter_mod_func(mod_save_prereq) is False
    assert filter_panel.filter_mod_func(mod_plain) is False
    filter_panel.active_troubleshooting_filters.clear()

    # Active Excluded filter
    filter_panel.active_troubleshooting_filters.add(TS_FILTER_EXCLUDED)
    assert filter_panel.filter_mod_func(mod_pinned) is False
    assert filter_panel.filter_mod_func(mod_excluded) is True
    assert filter_panel.filter_mod_func(mod_save_prereq) is False
    assert filter_panel.filter_mod_func(mod_plain) is False
    filter_panel.active_troubleshooting_filters.clear()

    # Active Save Prereq filter
    filter_panel.active_troubleshooting_filters.add(TS_FILTER_SAVE_PREREQ)
    assert filter_panel.filter_mod_func(mod_pinned) is False
    assert filter_panel.filter_mod_func(mod_excluded) is False
    assert filter_panel.filter_mod_func(mod_save_prereq) is True
    assert filter_panel.filter_mod_func(mod_plain) is False
    filter_panel.active_troubleshooting_filters.clear()

    # Exclude "Excluded (Never Include)" from results
    filter_panel.excluded_troubleshooting_filters.add(TS_FILTER_EXCLUDED)
    assert filter_panel.filter_mod_func(mod_pinned) is True
    assert filter_panel.filter_mod_func(mod_excluded) is False
    assert filter_panel.filter_mod_func(mod_save_prereq) is True
    assert filter_panel.filter_mod_func(mod_plain) is True
    filter_panel.excluded_troubleshooting_filters.clear()


def test_troubleshooting_scoping_accordion_and_reset(filter_panel):
    """Test that Troubleshooting filter group appears only in scoping mode and resets properly."""
    from dunamodmanager.core.troubleshooting.constants import TS_FILTER_PINNED

    # By default, window has no _bisection_scoping_game_id
    filter_panel.window._bisection_scoping_game_id = None
    assert filter_panel.is_scoping_mode is False

    filter_panel.window._bisection_scoping_game_id = "test_game"
    assert filter_panel.is_scoping_mode is True

    # Reset clears troubleshooting filters
    filter_panel.active_troubleshooting_filters.add(TS_FILTER_PINNED)
    assert filter_panel.has_active_filters is True
    filter_panel.reset_filters()
    assert len(filter_panel.active_troubleshooting_filters) == 0
    assert len(filter_panel.excluded_troubleshooting_filters) == 0
    assert filter_panel.has_active_filters is False


def test_sql_query_expander_placement_and_interaction(filter_panel):
    """Test that the Advanced SQL Query widget is embedded inside the scrolled container
    and collapsed by default.
    """
    assert hasattr(filter_panel, "sql_expander")
    assert filter_panel.sql_expander is not None
    assert filter_panel.sql_expander.get_expanded() is False

    # Verify that it is inside filter_scroll so scrolling brings it into view
    assert filter_panel.sql_expander.get_ancestor(Gtk.ScrolledWindow) == filter_panel.filter_scroll

    # Verify expandable multi-line text view and stubs menu button
    assert hasattr(filter_panel, "sql_text_view")
    assert hasattr(filter_panel, "sql_stubs_btn")
    assert filter_panel.sql_stubs_btn.get_popover() is not None

    # Test query buffer manipulation and clearing
    filter_panel.sql_buffer.set_text("SELECT mod_uid FROM mod_metadata")
    assert filter_panel._get_sql_query_text() == "SELECT mod_uid FROM mod_metadata"

    filter_panel.sql_matched_ids = {"mod_1"}
    filter_panel._on_clear_sql_query(notify=False)
    assert filter_panel.sql_matched_ids is None
    assert filter_panel._get_sql_query_text() == ""


def test_filter_panel_localizes_status_values_and_show_more_button(filter_panel, monkeypatch):
    """Verify Status filter checkboxes and bounded Show more button use translations."""
    from gi.repository import Gio

    from dunamodmanager.core.models.enums import ModStatus
    from dunamodmanager.gui.models import ModItem

    store = Gio.ListStore.new(ModItem)
    for idx in range(filter_panel._GROUP_PAGE_SIZE + 5):
        item = ModItem(
            mod_uid=f"mod_{idx}", title=f"Test Mod {idx}", active_status=ModStatus.ENABLED
        )
        item.categories = f"Category {idx:02d}"
        store.append(item)

    filter_panel.window.list_store = store
    monkeypatch.setattr(filter_panel, "get_mapped", lambda: True)
    monkeypatch.setattr(
        "dunamodmanager.gui.library_pane.filter_panel.translate",
        lambda key, **kwargs: "Mostrar más" if key == "ui.library.filter.show_more" else f"T:{key}",
    )
    filter_panel.build_filter_panel_content(refresh_metadata=False)

    expanders = list(filter_panel._filter_expanders)
    status_exp = next(e for e in expanders if e.get_label() == "T:ui.library.filter.groups.status")
    status_labels = []
    child = status_exp.get_child().get_first_child()
    while child is not None:
        row = child.get_first_child()
        while row is not None:
            chk = row.get_first_child()
            if isinstance(chk, Gtk.CheckButton) and isinstance(chk.get_child(), Gtk.Label):
                status_labels.append(chk.get_child().get_text())
            row = row.get_next_sibling()
        child = child.get_next_sibling()

    assert status_labels == [
        "T:ui.common.mod_status.enabled",
        "T:ui.common.mod_status.active_tool",
        "T:ui.common.mod_status.disabled",
        "T:ui.common.mod_status.downloaded",
    ]

    cat_exp = next(e for e in expanders if e.get_label() == "T:ui.library.filter.groups.categories")
    cat_exp.set_expanded(True)
    buttons = []
    c = cat_exp.get_child().get_first_child()
    while c is not None:
        if isinstance(c, Gtk.Button):
            buttons.append(c)
        c = c.get_next_sibling()
    assert any(b.get_visible() and b.get_label() == "Mostrar más" for b in buttons)


pytestmark = pytest.mark.usefixtures("test_plugin")
