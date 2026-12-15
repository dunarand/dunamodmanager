"""Behavioral coverage for source, dependency and organization facets."""

from types import SimpleNamespace
from unittest.mock import Mock

import gi
import pytest

# Select GTK before importing the widgets under test.
gi.require_version("Gtk", "4.0")
from gi.repository import Gio, GLib, Gtk  # noqa: E402

from dunamodmanager.core.config import config  # noqa: E402
from dunamodmanager.core.i18n import translate  # noqa: E402
from dunamodmanager.core.models import ModSourceType  # noqa: E402
from dunamodmanager.gui.library_pane.filter_matcher import contextual_counts  # noqa: E402
from dunamodmanager.gui.library_pane.filter_panel import FilterPanel  # noqa: E402
from dunamodmanager.gui.models import ModItem  # noqa: E402


@pytest.fixture
def library_panel(monkeypatch):
    jobs = []
    monkeypatch.setattr(
        "dunamodmanager.gui.library_pane.filter_panel.run_in_background",
        lambda task, success, error: jobs.append((task, success, error)),
    )
    manager = SimpleNamespace(
        get_core_mod_uids=Mock(return_value=set()),
        get_utility_mod_uids=Mock(return_value=set()),
        get_unsatisfied_mod_uids=Mock(return_value=set()),
        get_dependents_for_mods_batch=Mock(return_value={}),
        get_tags=Mock(return_value=[]),
    )
    window = SimpleNamespace(
        list_store=Gio.ListStore.new(ModItem), manager=manager, _search_query=""
    )
    panel = FilterPanel(window)
    window.filter = Gtk.CustomFilter.new(panel.filter_mod_func)
    window.filter_model = Gtk.FilterListModel.new(window.list_store, window.filter)
    monkeypatch.setattr(panel, "get_mapped", lambda: True)
    return panel, jobs


def add_mod(panel, uid, source=ModSourceType.NEXUS, **kwargs):
    item = ModItem(mod_uid=uid, source=source, title=f"Synthetic {uid}", **kwargs)
    panel.window.list_store.append(item)
    return item


def complete(job):
    task, success, error = job
    try:
        result = task()
    except Exception as exc:
        error(exc)
    else:
        success(result)


def matching_ids(panel):
    return {item.mod_uid for item in panel.window.list_store if panel.filter_mod_func(item)}


def test_sources_include_or_exclude_and_combine_with_other_groups(library_panel):
    panel, _jobs = library_panel
    for source in ModSourceType:
        add_mod(panel, source.value, source, categories="chosen")
    add_mod(panel, "other_category", ModSourceType.GITHUB, categories="other")
    panel.active_source_filters.update({ModSourceType.GITHUB, ModSourceType.NEXUS})
    panel.active_category_filters.add("chosen")
    assert matching_ids(panel) == {"github", "nexus"}
    panel.excluded_source_filters.add(ModSourceType.GITHUB)
    assert matching_ids(panel) == {"nexus"}
    panel.active_source_filters.clear()
    assert matching_ids(panel) == {"nexus", "offsite", "thunderstore"}
    panel.active_category_filters.clear()
    panel.excluded_source_filters.update(ModSourceType)
    assert matching_ids(panel) == set()


def test_properties_or_within_groups_and_across_groups(library_panel):
    panel, _jobs = library_panel
    update = add_mod(panel, "update")
    update._active_is_outdated = True
    add_mod(panel, "multiple", files=[{}, {}])
    add_mod(panel, "repair", needs_repair=True)
    add_mod(panel, "standard")
    panel._cached_core_ids = {"update", "repair"}
    panel._cached_utility_ids = {"multiple"}
    panel.filter_can_be_updated = True
    panel.filter_multiple_versions = True
    panel.filter_core_mods = True
    panel.filter_utility_mods = True
    assert matching_ids(panel) == {"update", "multiple"}
    panel.filter_needs_repair = True
    assert matching_ids(panel) == set()
    panel.filter_unsatisfied_deps = True
    panel._cached_unsatisfied_ids = {"multiple"}
    assert matching_ids(panel) == {"multiple"}
    panel.exclude_multiple_versions = True
    assert matching_ids(panel) == set()


def test_untagged_ignores_automatic_tags_and_ors_with_user_tags(library_panel):
    panel, _jobs = library_panel
    add_mod(panel, "empty")
    add_mod(panel, "automatic", user_tags=[{"tag_id": "system_source", "name": "Source"}])
    add_mod(panel, "system", user_tags=[{"name": "Automatic", "is_system": True}])
    add_mod(panel, "internal", user_tags=[{"name": "Internal", "is_internal": True}])
    add_mod(panel, "tagged", user_tags=[{"tag_id": "custom", "name": "Organized"}])
    add_mod(panel, "other", user_tags=[{"name": "Other"}])
    panel.filter_untagged = True
    assert matching_ids(panel) == {"empty", "automatic", "system", "internal"}
    panel.active_tag_filters.add("Organized")
    assert matching_ids(panel) == {"empty", "automatic", "system", "internal", "tagged"}
    panel.exclude_untagged = True
    assert matching_ids(panel) == {"tagged"}
    panel.excluded_tag_filters.add("Organized")
    assert matching_ids(panel) == set()


def test_has_dependents_uses_loaded_library_and_dependency_selections_use_union(library_panel):
    panel, jobs = library_panel
    for uid in ("base_a", "base_b", "dependent_a", "dependent_b", "standalone"):
        add_mod(panel, uid)
    panel.window.manager.get_dependents_for_mods_batch.return_value = {
        "base_a": [{"mod_uid": "dependent_a"}],
        "base_b": [{"mod_uid": "dependent_b"}],
        "standalone": [{"mod_uid": "not_in_library"}, {"mod_uid": "standalone"}],
    }
    panel.build_filter_panel_content()
    complete(jobs.pop())
    panel.filter_has_dependents = True
    assert matching_ids(panel) == {"base_a", "base_b"}
    panel.set_dependency_filter("base_a")
    panel.set_dependency_filter("base_b")
    assert matching_ids(panel) == {"base_a", "base_b", "dependent_a", "dependent_b"}
    panel.exclude_has_dependents = True
    assert matching_ids(panel) == {"dependent_a", "dependent_b"}
    panel.set_dependency_filter("base_a", include=False)
    assert matching_ids(panel) == {"dependent_b"}


def test_contextual_counts_ignore_own_group_but_keep_search_sql_and_hidden_tags(library_panel):
    panel, _jobs = library_panel
    add_mod(panel, "alpha", ModSourceType.GITHUB)
    add_mod(panel, "beta", ModSourceType.NEXUS, user_tags=[{"name": "Organized"}])
    add_mod(panel, "gamma", ModSourceType.OFFSITE)
    add_mod(
        panel, "hidden", ModSourceType.GITHUB, user_tags=[{"name": "Secret", "is_hidden": True}]
    )
    panel._cached_has_dependents_ids = {"alpha", "beta"}
    panel.active_source_filters.add(ModSourceType.GITHUB)
    panel.excluded_source_filters.add(ModSourceType.NEXUS)
    counts = contextual_counts(panel, panel.window.list_store)
    assert counts["sources", "github"] == 1
    assert counts["sources", "nexus"] == 1  # Own exclusion does not erase its badge.
    assert counts["sources", "offsite"] == 1
    assert counts["dependencies", "has_dependents"] == 1
    assert counts["tag_properties", "untagged"] == 1
    panel.filter_untagged = True
    counts = contextual_counts(panel, panel.window.list_store)
    assert counts["sources", "nexus"] == 0  # Tags still constrain other groups.
    panel.window._search_query = "alpha"
    panel.sql_matched_ids = {"beta"}
    assert not contextual_counts(panel, panel.window.list_store)
    panel.sql_matched_ids = {"alpha"}
    assert contextual_counts(panel, panel.window.list_store)["sources", "github"] == 1


def test_badges_and_matching_refresh_when_source_changes_without_row_changes(library_panel):
    panel, _jobs = library_panel
    item = add_mod(panel, "moving", ModSourceType.GITHUB)
    panel.build_filter_panel_content(refresh_metadata=False)
    panel.active_source_filters.add(ModSourceType.GITHUB)
    panel._notify_filter_changed()
    assert panel.window.filter_model.get_n_items() == 1
    assert panel._count_badges["sources", "github"].get_text() == "1"
    item.update_from_dict({"source": ModSourceType.NEXUS})
    panel.build_filter_panel_content(refresh_metadata=False)
    panel._notify_filter_changed()
    assert panel.window.filter_model.get_n_items() == 0
    assert panel._count_badges["sources", "github"].get_text() == "0"
    assert panel._count_badges["sources", "nexus"].get_text() == "1"
    assert panel._count_badges["sources", "thunderstore"].get_text() == "0"


@pytest.mark.parametrize("property_name", ["filter_has_dependents", "filter_untagged"])
def test_new_property_controls_cycle_and_reset(library_panel, property_name):
    panel, _jobs = library_panel
    add_mod(panel, "plain")
    panel.build_filter_panel_content(refresh_metadata=False)
    key = "has_dependents" if property_name == "filter_has_dependents" else "untagged"
    title = translate(f"ui.library.filter.properties.{key}").lower()
    row = next(row for row, text, _group in panel._filter_item_rows if text == title)
    check = row.get_first_child()
    check.emit("activate")
    assert getattr(panel, property_name)
    assert panel.has_active_filters
    check.emit("activate")
    assert not getattr(panel, property_name)
    assert getattr(panel, property_name.replace("filter_", "exclude_"))
    panel.active_source_filters.add(ModSourceType.NEXUS)
    panel.excluded_source_filters.add(ModSourceType.GITHUB)
    panel.reset_filters()
    assert not panel.has_active_filters
    assert matching_ids(panel) == {"plain"}


def test_metadata_is_deferred_and_stale_results_and_errors_preserve_current_state(
    library_panel, caplog
):
    panel, jobs = library_panel
    add_mod(panel, "base")
    add_mod(panel, "dependent")
    panel.window.manager.get_dependents_for_mods_batch.return_value = {
        "base": [{"mod_uid": "dependent"}]
    }
    panel.refresh_filter_ids()
    old_job = jobs.pop()
    panel.window.manager.get_dependents_for_mods_batch.assert_not_called()
    panel.refresh_filter_ids()
    complete(jobs.pop())
    panel.filter_has_dependents = True
    assert matching_ids(panel) == {"base"}
    panel.window.manager.get_dependents_for_mods_batch.return_value = {}
    complete(old_job)
    assert matching_ids(panel) == {"base"}
    panel.window.manager.get_tags.side_effect = PermissionError("Synthetic metadata access failure")
    panel.refresh_filter_ids()
    complete(jobs.pop())
    assert matching_ids(panel) == {"base"}
    assert "Failed to refresh library filter metadata" in caplog.text
    panel.window.manager.get_tags.side_effect = None
    panel.window.list_store.remove_all()
    panel.refresh_filter_ids()
    complete(jobs.pop())
    assert not panel._cached_has_dependents_ids
    assert not matching_ids(panel)


def test_game_switch_rejects_previous_metadata(library_panel, monkeypatch):
    panel, jobs = library_panel
    add_mod(panel, "base")
    panel.refresh_filter_ids()
    job = jobs.pop()
    monkeypatch.setattr(config, "get_active_game_id", lambda: "another_test_game")
    panel.window.manager.get_dependents_for_mods_batch.return_value = {
        "base": [{"mod_uid": "base"}]
    }
    complete(job)
    assert not panel._cached_dependents_by_uid


def test_panel_order_and_source_controls_survive_rebuilds(library_panel):
    panel, _jobs = library_panel
    add_mod(
        panel,
        "local",
        ModSourceType.OFFSITE,
        author="Synthetic Author",
        categories="Synthetic Category",
    )
    add_mod(panel, "remote", ModSourceType.GITHUB)
    panel.build_filter_panel_content(refresh_metadata=False)
    expected = [
        "status",
        "sources",
        "versions",
        "maintenance",
        "user_tags",
        "categories",
        "authors",
        "tier",
        "dependencies",
    ]
    assert [expander.get_label() for expander in panel._filter_expanders] == [
        translate(f"ui.library.filter.groups.{key}") for key in expected
    ]
    sources = panel._filter_expanders[1]
    assert sources.get_expanded()
    local_row = panel._count_badges["sources", "offsite"].get_parent()
    check = local_row.get_first_child()
    check.emit("activate")
    assert matching_ids(panel) == {"local"}
    check.emit("activate")
    assert matching_ids(panel) == {"remote"}
    sources.set_expanded(False)
    # An author change forces a row rebuild; source selection and collapsed state survive.
    add_mod(panel, "another", ModSourceType.OFFSITE, author="Another Author")
    panel.build_filter_panel_content(refresh_metadata=False)
    assert matching_ids(panel) == {"remote"}
    assert not panel._filter_expanders[1].get_expanded()
    panel.reset_filters()
    assert matching_ids(panel) == {"local", "remote", "another"}


def test_hidden_rooted_panel_rebuilds_latest_facets_on_map(library_panel, monkeypatch):
    from tests.async_helpers import wait_until

    panel, jobs = library_panel
    add_mod(panel, "first", ModSourceType.GITHUB, author="First Author")
    host = Gtk.Window()
    host.set_child(panel)
    monkeypatch.delattr(panel, "get_mapped")
    try:
        panel.build_filter_panel_content()
        assert jobs
        add_mod(panel, "second", ModSourceType.NEXUS, author="Second Author")
        panel.active_source_filters.add(ModSourceType.NEXUS)
        complete(jobs[-1])
        assert matching_ids(panel) == {"second"}
        assert panel.filter_groups_box.get_first_child() is None
        Gtk.Widget.set_visible(host, True)
        wait_until(lambda: panel.get_mapped() and not panel._content_dirty)
        assert panel.filter_groups_box.get_first_child() is not None
        assert panel._count_badges["sources", "nexus"].get_text() == "1"
        assert panel._count_badges["sources", "github"].get_text() == "1"
        source_check = panel._count_badges["sources", "nexus"].get_parent().get_first_child()
        source_check.emit("activate")
        assert matching_ids(panel) == {"first"}
        assert panel._count_badges["sources", "nexus"].get_text() == "1"
    finally:
        panel.cleanup()
        host.destroy()


def test_destroyed_panel_ignores_metadata_delivery(library_panel):
    panel, jobs = library_panel
    add_mod(panel, "base")
    panel.refresh_filter_ids()
    panel.window.manager.get_tags.return_value = [{"name": "late"}]
    panel.cleanup()
    complete(jobs[-1])
    assert panel._available_tags == []
    assert panel.filter_groups_box.get_first_child() is None


@pytest.mark.parametrize(("group", "prefix"), [("authors", "Creator"), ("categories", "Category")])
def test_paged_facet_search_retains_matches_selections_and_counts(library_panel, group, prefix):
    panel, _jobs = library_panel
    for idx in range(500):
        add_mod(
            panel, f"mod_{idx:03d}", author=f"Creator_{idx:03d}", categories=f"Category_{idx:03d}"
        )

    def get_expander():
        return next(
            exp
            for exp in panel._filter_expanders
            if exp.get_label() == translate(f"ui.library.filter.groups.{group}")
        )

    def visible_choices():
        return {
            text: row.get_first_child()
            for row, text, exp in panel._filter_item_rows
            if exp is expander and row.get_visible()
        }

    def search_group(query):
        entry = panel.category_search_entries[group]
        entry.set_text(query)
        entry.emit("search-changed")

    def activate(check):
        assert isinstance(check, Gtk.CheckButton)
        check.emit("activate")
        context = GLib.MainContext.default()
        while context.pending():
            context.iteration(False)

    def keys(indices):
        return {f"{prefix.lower()}_{idx:03d}" for idx in indices}

    panel.build_filter_panel_content(refresh_metadata=False)
    expander = get_expander()
    expander.set_expanded(True)
    more_btn = expander.get_child().get_last_child()
    assert isinstance(more_btn, Gtk.Button)
    assert more_btn.get_visible()
    assert visible_choices().keys() == keys(range(50))
    assert sum(exp is expander for _row, _text, exp in panel._filter_item_rows) == 50

    global_query = f" {prefix.upper()}_1 "
    panel.on_filter_key_search_changed(global_query)
    assert visible_choices().keys() == keys(range(100, 150))
    assert more_btn.get_visible()
    more_btn.emit("clicked")
    assert visible_choices().keys() == keys(range(100, 200))
    assert not more_btn.get_visible()

    included, excluded = (f"{prefix.lower()}_{idx}" for idx in (195, 196))
    activate(visible_choices()[included])
    assert {item.mod_uid for item in panel.window.filter_model} == {"mod_195"}
    activate(visible_choices()[excluded])
    activate(visible_choices()[excluded])
    assert {item.mod_uid for item in panel.window.filter_model} == {"mod_195"}
    assert visible_choices().keys() == keys(range(100, 200))
    source_count = panel._count_badges["sources", "nexus"]
    assert source_count.get_text() == "1"

    search_group("095")
    assert not visible_choices()
    assert not more_btn.get_visible()
    search_group("95")
    assert visible_choices().keys() == {included}
    panel.update_contextual_counts()
    assert visible_choices().keys() == {included}
    assert source_count.get_text() == "1"
    search_group("")
    assert visible_choices().keys() == keys([*range(100, 148), 195, 196])
    assert more_btn.get_visible()

    search_group("95")
    add_mod(panel, "new_facet_value", author="Creator_500", categories="Category_500")
    panel.build_filter_panel_content(refresh_metadata=False)
    expander = get_expander()
    assert panel.category_search_entries[group].get_text() == "95"
    assert visible_choices().keys() == {included}
    panel.on_filter_key_search_changed("")
    assert visible_choices().keys() == keys(range(95, 500, 100))
    search_group("")
    choices = visible_choices()
    assert choices.keys() == keys([*range(48), 195, 196])
    assert choices[included].get_active()
    assert choices[excluded].get_inconsistent()
    assert {item.mod_uid for item in panel.window.filter_model} == {"mod_195"}

    activate(choices[included])  # Include -> exclude -> neutral.
    activate(visible_choices()[included])
    assert {item.mod_uid for item in panel.window.filter_model} == {
        *(f"mod_{idx:03d}" for idx in range(500) if idx != 196),
        "new_facet_value",
    }
    assert visible_choices().keys() == keys([*range(49), 196])
    assert panel._count_badges["sources", "nexus"].get_text() == "500"


def test_user_tags_deferred_until_expanded(library_panel):
    panel, _jobs = library_panel
    add_mod(panel, "tagged", user_tags=[{"name": "Tag_01"}])
    panel._available_tags = [{"name": f"Tag_{idx:02d}"} for idx in range(20)]
    panel.build_filter_panel_content(refresh_metadata=False)

    tags_exp = next(
        exp
        for exp in panel._filter_expanders
        if exp.get_label() == translate("ui.library.filter.groups.user_tags")
    )
    assert not tags_exp.get_expanded()
    # Only the Untagged property row is materialized while User Tags is collapsed.
    initial_tag_rows = [text for _row, text, exp in panel._filter_item_rows if exp is tags_exp]
    assert len(initial_tag_rows) == 1
    assert ("tags", "Tag_01") not in panel._count_badges

    tags_exp.set_expanded(True)
    expanded_tag_rows = [text for _row, text, exp in panel._filter_item_rows if exp is tags_exp]
    assert len(expanded_tag_rows) == 21
    assert panel._count_badges["tags", "Tag_01"].get_text() == "1"


def test_dependency_mod_cache_cleared_on_game_switch_and_clear(library_panel, monkeypatch):
    panel, jobs = library_panel
    mod = add_mod(panel, "base_mod")
    panel.set_dependency_filter("base_mod", item=mod, include=True)
    assert "base_mod" in panel._dependency_mod_cache

    panel.clear_dependency_filters()
    assert not panel._dependency_mod_cache

    panel.set_dependency_filter("base_mod", item=mod, include=True)
    assert "base_mod" in panel._dependency_mod_cache
    monkeypatch.setattr(config, "get_active_game_id", lambda: "another_test_game")
    panel.refresh_filter_ids()
    assert not panel._dependency_mod_cache
    jobs.clear()


def test_refresh_filter_ids_skips_filter_changed_when_no_metadata_filters_active(
    library_panel, monkeypatch
):
    panel, jobs = library_panel
    add_mod(panel, "mod_a")
    changed_calls: list[int] = []
    orig_changed = panel.window.filter.changed
    monkeypatch.setattr(
        panel.window.filter,
        "changed",
        lambda hint: (changed_calls.append(int(hint)), orig_changed(hint)),
    )

    panel.refresh_filter_ids()
    complete(jobs.pop())
    assert changed_calls == []

    panel.filter_core_mods = True
    panel.refresh_filter_ids()
    complete(jobs.pop())
    assert len(changed_calls) == 1


def test_per_mod_dependency_checkbox_notifies_filter_once(library_panel, monkeypatch):
    panel, _jobs = library_panel
    add_mod(panel, "framework_uid")
    panel.build_filter_panel_content(refresh_metadata=False)

    changed_calls: list[int] = []
    orig_changed = panel.window.filter.changed
    monkeypatch.setattr(
        panel.window.filter,
        "changed",
        lambda hint: (changed_calls.append(int(hint)), orig_changed(hint)),
    )

    assert panel.dep_search_entry is not None
    panel.dep_search_entry.set_text("Synthetic")
    panel._rebuild_dependency_results()

    def _find_dep_checkbox(widget):
        child = widget.get_first_child()
        while child is not None:
            if isinstance(child, Gtk.CheckButton):
                lbl = child.get_child()
                if isinstance(lbl, Gtk.Label) and "Synthetic" in lbl.get_text():
                    return child
            found = _find_dep_checkbox(child)
            if found is not None:
                return found
            child = child.get_next_sibling()
        return None

    dep_chk = _find_dep_checkbox(panel._dep_expander.get_child())
    assert dep_chk is not None
    dep_chk.emit("activate")
    ctx = GLib.MainContext.default()
    while ctx.pending():
        ctx.iteration(False)
    assert len(changed_calls) == 1
