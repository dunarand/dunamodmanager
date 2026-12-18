"""Tests for ModPropertiesWindow inline subview refresh and targeted reactivity."""

from unittest.mock import MagicMock, patch

import gi
import pytest

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, Gtk  # noqa: E402

from dunamodmanager.core.config import config  # noqa: E402
from dunamodmanager.core.events import DependenciesUpdated  # noqa: E402
from dunamodmanager.gui.mod_details.pane import ModDetailsPane  # noqa: E402
from dunamodmanager.gui.mod_details.properties_window import ModPropertiesWindow  # noqa: E402
from dunamodmanager.gui.models import ModItem  # noqa: E402
from tests.async_helpers import wait_until  # noqa: E402


@pytest.fixture(autouse=True)
def cleanup_properties_window_singleton():
    """Reset ModPropertiesWindow singleton before and after each test."""
    ModPropertiesWindow._instance = None
    yield
    if ModPropertiesWindow._instance is not None:
        try:
            ModPropertiesWindow._instance.close()
        except Exception:
            pass
        ModPropertiesWindow._instance = None


@pytest.mark.parametrize("source", ["nexus", "offsite"])
def test_open_description_does_not_select_title(monkeypatch, source):
    """Opening and reusing properties leaves text unselected but still copyable."""
    monkeypatch.setattr(
        "dunamodmanager.gui.mod_details.properties_window.run_in_background",
        lambda *args, **kwargs: None,
    )
    item = ModItem(
        mod_uid="4fde5337-590d-5da8-96b7-16b0e70d9773",
        source=source,
        title="Test Subject Mod",
        author="Test Author",
    )
    win = ModPropertiesWindow.open(item=item, manager=MagicMock())
    # Window.present is stubbed by the GUI fixture; map through Gtk.Widget instead.
    Gtk.Widget.set_visible(win, True)
    wait_until(win.get_mapped)

    assert win.get_focus() is win.btn_origin
    assert not win.desc_title_label.get_selection_bounds()[0]
    assert not win.desc_subtitle_label.get_selection_bounds()[0]

    win.desc_title_label.grab_focus()
    win.desc_title_label.select_region(0, -1)
    assert win.desc_title_label.get_selection_bounds()[0]

    assert ModPropertiesWindow.open(item=item) is win
    assert win.get_focus() is win.btn_origin
    assert not win.desc_title_label.get_selection_bounds()[0]
    win.close()


def test_override_toggle_inline_refresh():
    """Test that toggling inline segmented requirement buttons updates row subtitle inline."""
    item = ModItem(
        mod_uid="4fde5337-590d-5da8-96b7-16b0e70d9773",
        title="Test Subject Mod",
        author="Author",
    )
    mock_manager = MagicMock()
    mock_manager.get_framework_overrides.return_value = {}
    mock_manager.get_core_mod_uids.return_value = set()
    mock_manager.get_utility_mod_uids.return_value = set()

    data = {
        "fw_overrides": {},
        "mod_override": None,
        "is_detected_core": False,
        "is_detected_utility": False,
        "reqs": [
            {
                "req_mod_uid": "c1eadddb-e1c2-5adf-9f58-198d45560e11",
                "req_mod_name": "Required Core Helper",
                "is_ignored": False,
                "is_optional_override": False,
                "notes": "Version >= 2.0",
            }
        ],
        "dlcs": [],
        "dependents": [],
        "installed_map": {"c1eadddb-e1c2-5adf-9f58-198d45560e11": "Required Core Helper"},
        "target_aliases": [],
        "search_candidates": [],
    }

    with patch(
        "dunamodmanager.gui.mod_details.properties_window.ModManager",
        return_value=mock_manager,
    ):
        win = ModPropertiesWindow(item=item, default_tab="dependencies")
        win._render_dependencies_page(win.deps_content, data)

        assert "c1eadddb-e1c2-5adf-9f58-198d45560e11" in win._upstream_rows
        req_row = win._upstream_rows["c1eadddb-e1c2-5adf-9f58-198d45560e11"]
        assert isinstance(req_row, Adw.ActionRow)

        from tests.async_helpers import widget_markup_label

        # Initial subtitle contains notes and safe markup escaping
        subtitle_markup = widget_markup_label(req_row, "subtitle")
        assert "Version" in subtitle_markup
        assert "&gt;=" in subtitle_markup

        # Find segmented ToggleButtons inside the flattened ActionRow:
        # [Required, Optional, Ignored]
        toggles: list[Gtk.ToggleButton] = []

        def _find_toggles(widget):
            if isinstance(widget, Gtk.ToggleButton):
                toggles.append(widget)
            child = widget.get_first_child()
            while child:
                _find_toggles(child)
                child = child.get_next_sibling()

        _find_toggles(req_row)
        assert len(toggles) == 3
        btn_req, btn_opt, btn_ign = toggles[0], toggles[1], toggles[2]
        assert btn_req.get_active() is True

        # Verify classification_group is demoted to the bottom of deps_content
        children = []
        c = win.deps_content.get_first_child()
        while c:
            children.append(c)
            c = c.get_next_sibling()
        assert len(children) >= 4
        assert children[-1] is win.classification_group
        child_count_before = len(children)

        # Toggle Ignored
        btn_ign.set_active(True)

        assert mock_manager.set_requirement_override.called
        call_args = mock_manager.set_requirement_override.call_args[0]
        assert call_args[1] == item.mod_uid
        assert call_args[2] == "c1eadddb-e1c2-5adf-9f58-198d45560e11"
        assert call_args[3] is True  # is_ignored
        assert call_args[4] is False  # is_optional

        # Check subtitle updated inline
        assert "Ignored" in (req_row.get_subtitle() or "")

        # Check deps_content was not wiped or replaced by a spinner
        child_count_after = 0
        c = win.deps_content.get_first_child()
        while c:
            child_count_after += 1
            c = c.get_next_sibling()
        assert child_count_after == child_count_before

        # Toggle Optional
        btn_opt.set_active(True)

        assert "Optional" in (req_row.get_subtitle() or "")
        win.close()


def test_async_load_does_not_insert_spinner_when_already_loaded(monkeypatch):
    """A refresh preserves rendered content while the next worker is pending."""
    from tests.async_helpers import run_in_background_sync, wait_until

    pending = []
    monkeypatch.setattr(
        "dunamodmanager.gui.mod_details.properties_window.run_in_background",
        lambda *args, **kwargs: pending.append((args, kwargs)),
    )
    item = ModItem(
        mod_uid="e56099db-5733-51ff-a2b5-5608400bdddb",
        title="Test Secondary Mod",
        author="Author",
    )
    mock_manager = MagicMock()
    mock_manager.get_framework_overrides.return_value = {}
    for name in (
        "get_core_mod_uids",
        "get_utility_mod_uids",
        "get_dependency_status",
        "get_mod_dlc_requirements",
        "get_dependents_for_mod",
        "get_aliases_for_target",
        "get_unresolved_external_requirements",
    ):
        getattr(mock_manager, name).return_value = []
    mock_manager.db.get_installed_mod_summaries.return_value = []
    with patch(
        "dunamodmanager.gui.mod_details.properties_window.ModManager",
        return_value=mock_manager,
    ):
        win = ModPropertiesWindow(item=item, default_tab="dependencies")
        try:
            pending.clear()
            win._load_dependencies_page_async()
            assert not win._deps_page_loaded
            assert win.deps_content.get_first_child() is None
            wait_until(lambda: win.deps_content.get_first_child() is not None)
            spinner_box = win.deps_content.get_first_child()
            spinner = spinner_box.get_first_child()
            assert isinstance(spinner, Gtk.Spinner)
            assert spinner.get_spinning()
            args, kwargs = pending.pop()
            run_in_background_sync(*args, **kwargs)
            assert win._deps_page_loaded
            content = win.deps_content.get_first_child()
            assert content is not None

            win._load_dependencies_page_async()
            assert win.deps_content.get_first_child() == content
            args, kwargs = pending.pop()
            run_in_background_sync(*args, **kwargs)
            assert win._deps_page_loaded
            assert win.deps_content.get_first_child() is not None
        finally:
            win.close()


def test_save_metadata_notifies_parent_and_callback():
    """Test that saving offsite metadata triggers on_item_updated and parent callbacks."""
    item = ModItem(
        mod_uid="52b0ae83-2845-5c13-850f-62d34cf7ea2a",
        title="Original Title",
        author="Original Author",
    )
    mock_manager = MagicMock()
    mock_manager.db.get_game_categories.return_value = [(1, "General")]
    mock_manager.update_offsite_metadata.return_value = None

    on_updated_callback = MagicMock()
    parent_window = Gtk.Window()
    parent_window.reload_mod_item = MagicMock()  # type: ignore
    parent_window.details_pane = MagicMock()  # type: ignore
    parent_window.details_pane.current_item = item

    with patch(
        "dunamodmanager.gui.mod_details.properties_window.ModManager",
        return_value=mock_manager,
    ):
        win = ModPropertiesWindow(
            item=item,
            default_tab="metadata",
            on_item_updated=on_updated_callback,
        )
        win.set_transient_for(parent_window)

        win.meta_title_row.set_text("Updated Title")
        win.meta_save_btn.emit("clicked")

        # on_item_updated callback was called
        assert on_updated_callback.called
        assert on_updated_callback.call_args[0][0] == item

        # parent.reload_mod_item was called
        assert parent_window.reload_mod_item.called
        assert parent_window.reload_mod_item.call_args[0][0] == str(item.mod_uid)

        # parent.details_pane.bind_item was called
        assert parent_window.details_pane.bind_item.called

        win.close()
        parent_window.destroy()


def test_pane_dependencies_updated_filtering():
    """Test that ModDetailsPane only refreshes requirements when event affects the mod."""
    mock_manager = MagicMock()
    current_item = ModItem(
        mod_uid="8d0bb8fd-7dd6-5ffd-955f-b66c8bf6bf8a",
        title="Active Mod",
        author="Author",
    )
    current_item.cached_requirements = (
        [
            {
                "req_mod_uid": "ca494f5c-f555-551a-b93a-d9c292f7bc63",
                "effective_req_uid": "ca494f5c-f555-551a-b93a-d9c292f7bc63",
                "replacement_mod_uid": None,
            }
        ],
        [],
    )

    with patch("dunamodmanager.gui.mod_details.pane.ModManager", return_value=mock_manager):
        pane = ModDetailsPane(manager=mock_manager)
        pane.current_item = current_item
        pane.refresh_requirements = MagicMock()

        active_game = config.get_active_game_id()

        # Case 1: Event for completely unrelated mod -> NO-OP
        unrelated_event = DependenciesUpdated(
            game_id=active_game,
            mod_uid="b4929aca-af91-5d36-a5a9-4a0c0568f1df",
        )
        pane._on_dependencies_updated_event(unrelated_event)
        assert pane.refresh_requirements.call_count == 0

        # Case 2: Event for the current mod itself -> REFRESH
        self_event = DependenciesUpdated(
            game_id=active_game,
            mod_uid="8d0bb8fd-7dd6-5ffd-955f-b66c8bf6bf8a",
        )
        pane._on_dependencies_updated_event(self_event)
        assert pane.refresh_requirements.call_count == 1

        # Case 3: Event for an upstream requirement mod -> REFRESH
        upstream_event = DependenciesUpdated(
            game_id=active_game,
            mod_uid="ca494f5c-f555-551a-b93a-d9c292f7bc63",
        )
        pane._on_dependencies_updated_event(upstream_event)
        assert pane.refresh_requirements.call_count == 2

        # Case 4: Bulk event (mod_uid is None) -> REFRESH
        bulk_event = DependenciesUpdated(
            game_id=active_game,
            mod_uid=None,
        )
        pane._on_dependencies_updated_event(bulk_event)
        assert pane.refresh_requirements.call_count == 3


def test_mod_properties_aliases_add_and_remove():
    """Test adding and removing dependency aliases in ModPropertiesWindow."""
    item = ModItem(
        mod_uid="f31e9c3a-e732-5da5-acd6-c36ca53cf33c",
        title="Modern Replacement Framework",
        author="Author",
    )
    mock_manager = MagicMock()
    mock_manager.get_framework_overrides.return_value = {}
    mock_manager.get_core_mod_uids.return_value = set()
    mock_manager.get_utility_mod_uids.return_value = set()

    data = {
        "fw_overrides": {},
        "mod_override": None,
        "is_detected_core": False,
        "is_detected_utility": False,
        "reqs": [],
        "dlcs": [],
        "dependents": [],
        "installed_map": {"9e2744d8-b7af-5be4-9ce4-9c1109c9c269": "Installed Legacy Mod"},
        "target_aliases": [
            {
                "source_mod_uid": "9e2744d8-b7af-5be4-9ce4-9c1109c9c269",
                "is_global": True,
                "scoped_mod_uid": "",
                "notes": "",
            },
            {
                "source_mod_uid": "e9538ba3-5f56-5b9d-a617-f9bc9f9a98ba",
                "is_global": True,
                "scoped_mod_uid": "",
                "notes": "External Helper",
            },
        ],
        "search_candidates": [
            {
                "mod_uid": "e9538ba3-5f56-5b9d-a617-f9bc9f9a98ba",
                "name": "External Helper",
                "title": "External Helper",
                "status": "Missing",
            }
        ],
    }

    with patch(
        "dunamodmanager.gui.mod_details.properties_window.ModManager",
        return_value=mock_manager,
    ):
        win = ModPropertiesWindow(item=item, default_tab="dependencies")
        win._render_dependencies_page(win.deps_content, data)

        alias_group = win.aliases_group

        action_rows: list[Adw.ActionRow] = []
        expander_rows: list[Adw.ExpanderRow] = []

        def _collect(w):
            if isinstance(w, Adw.ExpanderRow):
                expander_rows.append(w)
                return
            elif isinstance(w, Adw.ActionRow):
                action_rows.append(w)
            c = w.get_first_child()
            while c:
                _collect(c)
                c = c.get_next_sibling()

        _collect(alias_group)
        assert len(action_rows) == 2
        assert len(expander_rows) == 1

        assert "Installed Legacy Mod" in action_rows[0].get_title()
        assert "External Helper" in action_rows[1].get_title()

        del_btn = None

        def _find_btn(w):
            nonlocal del_btn
            if isinstance(w, Gtk.Button):
                del_btn = w
                return
            ch = w.get_first_child()
            while ch and not del_btn:
                _find_btn(ch)
                ch = ch.get_next_sibling()

        _find_btn(action_rows[0])
        assert del_btn is not None
        del_btn.emit("clicked")

        assert mock_manager.remove_dependency_alias.called
        del_kwargs = mock_manager.remove_dependency_alias.call_args.kwargs
        del_args = mock_manager.remove_dependency_alias.call_args[0]
        assert del_args[1] == "9e2744d8-b7af-5be4-9ce4-9c1109c9c269"
        assert del_kwargs["target_mod_uid"] == "f31e9c3a-e732-5da5-acd6-c36ca53cf33c"

        add_exp = expander_rows[0]
        entry_rows: list[Adw.EntryRow] = []
        add_btn = None

        def _find_inputs(w):
            nonlocal add_btn
            if isinstance(w, Adw.EntryRow):
                entry_rows.append(w)
            elif isinstance(w, Gtk.Button) and w.has_css_class("suggested-action"):
                add_btn = w
            ch = w.get_first_child()
            while ch:
                _find_inputs(ch)
                ch = ch.get_next_sibling()

        _find_inputs(add_exp)
        assert len(entry_rows) >= 2
        assert add_btn is not None

        source_id_row = entry_rows[0]
        source_name_row = entry_rows[1]

        # Case 1: Empty source mod ID
        source_id_row.set_text("")
        source_name_row.set_text("")
        add_btn.emit("clicked")
        assert not mock_manager.set_dependency_alias.called

        # Case 2: Populated source mod ID
        source_id_row.set_text("e9538ba3-5f56-5b9d-a617-f9bc9f9a98ba")
        source_name_row.set_text("Test Framework 5.x")
        add_btn.emit("clicked")

        assert mock_manager.set_dependency_alias.called
        call_kwargs = mock_manager.set_dependency_alias.call_args.kwargs
        assert call_kwargs["source_mod_uid"] == "e9538ba3-5f56-5b9d-a617-f9bc9f9a98ba"
        assert call_kwargs["target_mod_uid"] == "f31e9c3a-e732-5da5-acd6-c36ca53cf33c"
        assert call_kwargs["target_mod_name"] == "Modern Replacement Framework"
        assert call_kwargs["is_global"] is True
        assert call_kwargs["notes"] == "Test Framework 5.x"

        assert source_id_row.get_text() == ""
        assert source_name_row.get_text() == ""

        win.close()


def test_properties_window_clamps_long_requirement_rows_and_runs_mutations_off_main(monkeypatch):
    """Verify requirement rows clamp long titles/subtitles and mutations use run_in_background."""
    from dunamodmanager.gui.mod_details import properties_window

    item = ModItem(
        mod_uid="4fde5337-590d-5da8-96b7-16b0e70d9773",
        title="Subject Mod",
        author="Author",
    )
    mock_manager = MagicMock()
    long_req_name = "Very Long Requirement & Dependency Name " * 5
    long_notes = "Requires configuration & version >= 2.0 " * 4

    data = {
        "fw_overrides": {},
        "mod_override": None,
        "is_detected_core": False,
        "is_detected_utility": False,
        "reqs": [
            {
                "req_mod_uid": "c1eadddb-e1c2-5adf-9f58-198d45560e11",
                "req_mod_name": long_req_name,
                "is_ignored": False,
                "is_optional_override": False,
                "notes": long_notes,
            }
        ],
        "dlcs": [{"dlc_name": "Expansion & Content Pack " * 4, "notes": "Required DLC " * 4}],
        "dependents": [
            {
                "mod_uid": "e85f46ad-2490-538b-844a-e8aa2e22df0c",
                "title": "Dependent Mod " * 6,
                "notes": "Depends on Subject " * 4,
            }
        ],
        "installed_map": {"e85f46ad-2490-538b-844a-e8aa2e22df0c": "Dependent Mod " * 6},
        "target_aliases": [
            {
                "source_mod_uid": "9e2744d8-b7af-5be4-9ce4-9c1109c9c269",
                "is_global": True,
                "scoped_mod_uid": "",
                "notes": "Alias Target " * 5,
            }
        ],
        "search_candidates": [],
    }

    with patch(
        "dunamodmanager.gui.mod_details.properties_window.ModManager",
        return_value=mock_manager,
    ):
        win = ModPropertiesWindow(item=item, default_tab="dependencies")
        win._render_dependencies_page(win.deps_content, data)

        req_row = win._upstream_rows["c1eadddb-e1c2-5adf-9f58-198d45560e11"]
        assert req_row.get_title_lines() == 1
        assert req_row.get_subtitle_lines() == 1
        assert long_req_name.strip() in (req_row.get_tooltip_text() or "")

        # Queue background calls instead of executing synchronously on click
        queued = []
        monkeypatch.setattr(
            properties_window,
            "run_in_background",
            lambda task, succ=None, err=None: queued.append((task, succ, err)),
        )

        # Find Delete button on req_row
        buttons: list[Gtk.Button] = []

        def _find_buttons(w):
            if isinstance(w, Gtk.Button):
                buttons.append(w)
            ch = w.get_first_child()
            while ch:
                _find_buttons(ch)
                ch = ch.get_next_sibling()

        _find_buttons(req_row)
        del_req_btn = next(b for b in buttons if b.has_css_class("destructive-action"))
        del_req_btn.emit("clicked")
        mock_manager.delete_mod_requirement.assert_not_called()
        assert len(queued) == 1
        task, succ, _err = queued.pop()
        task()
        mock_manager.delete_mod_requirement.assert_called_once()

        # Toggle segmented override button -> queued via run_in_background
        toggles: list[Gtk.ToggleButton] = []

        def _find_toggles(w):
            if isinstance(w, Gtk.ToggleButton):
                toggles.append(w)
            ch = w.get_first_child()
            while ch:
                _find_toggles(ch)
                ch = ch.get_next_sibling()

        _find_toggles(req_row)
        toggles[1].set_active(True)
        mock_manager.set_requirement_override.assert_not_called()
        assert len(queued) == 1
        task, succ, _err = queued.pop()
        task()
        mock_manager.set_requirement_override.assert_called_once()
        succ(None)

        win.close()


@pytest.fixture(autouse=True)
def metadata_workers(monkeypatch):
    from dunamodmanager.gui.mod_details import properties_window

    def run(task, on_success=None, on_error=None):
        try:
            result = task()
        except Exception as error:
            if on_error:
                on_error(error)
            else:
                raise
        else:
            if on_success:
                on_success(result)

    monkeypatch.setattr(properties_window, "run_in_background", run)
