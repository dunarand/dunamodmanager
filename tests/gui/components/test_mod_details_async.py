"""Behavioral checks for background mod inspection and stale-result rejection."""

import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import MagicMock

import gi
import pytest

from dunamodmanager.core.manager import ModManager
from dunamodmanager.core.models.enums import ModSourceType, ModStatus, ModTier
from dunamodmanager.gui.mod_details import ModDetailsPane
from dunamodmanager.gui.mod_details.configuration_section import ModConfigurationSection
from dunamodmanager.gui.mod_details.staging_watcher import StagingWatcher
from dunamodmanager.gui.models import ModItem
from tests.integration.identity_helpers import local_mod_identity

gi.require_version("Gtk", "4.0")
from gi.repository import GLib, Gtk  # noqa: E402


@pytest.fixture
def queued_inspections(monkeypatch):
    pending = []

    def dispatch(task, on_success=None, on_error=None):
        pending.append((task, on_success, on_error))

    for module in ("pane", "configuration_section", "staging_watcher"):
        monkeypatch.setattr(f"dunamodmanager.gui.mod_details.{module}.run_in_background", dispatch)
    return pending


def complete(job):
    task, success, failure = job
    with ThreadPoolExecutor(max_workers=1) as executor:
        try:
            result = executor.submit(task).result(timeout=10)
        except Exception as error:
            if failure is None:
                raise
            failure(error)
        else:
            if success:
                success(result)


def staged_item():
    return ModItem(
        mod_uid="00000000-0000-4000-8000-000000000001",
        title="Test Mod",
        files=[{"file_name": "test.zip", "status": ModStatus.DISABLED}],
        active_file_name="test.zip",
    )


def test_details_show_source_and_follow_dependency_tier(
    isolated_db, test_plugin, monkeypatch, queued_inspections
):
    game = test_plugin.domain_name
    monkeypatch.setattr(
        "dunamodmanager.gui.mod_details.pane.config.get_active_game_id", lambda: game
    )
    library = local_mod_identity(isolated_db, game).mod_uid
    consumer = local_mod_identity(isolated_db, game).mod_uid
    ui_thread = threading.get_ident()
    manager = ModManager(db=isolated_db)
    classify_mod_tiers = manager.classify_mod_tiers

    def classify(*args, **kwargs):
        assert threading.get_ident() != ui_thread
        return classify_mod_tiers(*args, **kwargs)

    monkeypatch.setattr(manager, "classify_mod_tiers", classify)
    pane = ModDetailsPane(manager=manager, is_popup=True)
    item = ModItem(mod_uid=library, title="Example Library", categories="Libraries")
    item.cached_requirements = ([], [])
    item.user_tags = []

    def complete_pending():
        context = GLib.MainContext.default()
        while context.pending():
            context.iteration(False)
        while queued_inspections:
            complete(queued_inspections.pop(0))

    try:
        pane.bind_item(item)
        assert pane._lbl_tier.get_text() == ""
        assert pane._lbl_source.get_text() == "Local"
        complete_pending()
        assert pane._lbl_tier.get_text() == "Regular Mod"

        for source, label in (
            (ModSourceType.NEXUS, "Nexus Mods"),
            (ModSourceType.GITHUB, "GitHub"),
            (ModSourceType.THUNDERSTORE, "Thunderstore"),
        ):
            item.update_from_dict({"source": source})
            pane.update_metadata(item)
            assert pane._lbl_source.get_text() == label

        isolated_db.save_mod_requirements(game, consumer, [{"req_mod_uid": library}])
        complete_pending()
        assert pane._lbl_tier.get_text() == "Shared Utility Mod"

        isolated_db.set_framework_override(game, library, ModTier.ENGINE)
        complete_pending()
        assert pane._lbl_tier.get_text() == "Core / Engine Mod"

        isolated_db.remove_framework_override(game, library)
        complete_pending()
        assert pane._lbl_tier.get_text() == "Shared Utility Mod"

        item.update_from_dict({"title": "Example Visual Edit", "categories": "Visuals"})
        pane.update_metadata(item)
        assert pane._lbl_tier.get_text() == "Shared Utility Mod"
        complete_pending()
        assert pane._lbl_tier.get_text() == "Regular Mod"
    finally:
        pane.cleanup()
        manager.close()


def test_details_tier_discards_previous_selection_and_handles_read_failure(
    isolated_db, queued_inspections, monkeypatch
):
    monkeypatch.setattr(
        "dunamodmanager.gui.mod_details.pane.config.get_active_game_id", lambda: "test_game"
    )
    manager = ModManager(db=isolated_db)
    first = staged_item()
    second = ModItem(mod_uid="00000000-0000-4000-8000-000000000002", title="Second Mod")

    def classify(_game, local_mods):
        if local_mods[0]["mod_uid"] == first.mod_uid:
            return {first.mod_uid: ModTier.ENGINE}
        raise PermissionError("dependency data unavailable")

    monkeypatch.setattr(manager, "classify_mod_tiers", classify)
    pane = ModDetailsPane(manager=manager, is_popup=True)
    try:
        pane.bind_item(first)
        old_jobs = queued_inspections[:]
        queued_inspections.clear()
        pane.bind_item(second)
        for job in queued_inspections:
            complete(job)
        assert pane._lbl_tier.get_text() == "Unknown"
        for job in old_jobs:
            complete(job)
        assert pane._lbl_tier.get_text() == "Unknown"
    finally:
        pane.cleanup()
        manager.close()


def test_file_inspection_runs_off_main_thread_and_reuses_valid_cache(
    tmp_path, monkeypatch, queued_inspections
):
    from dunamodmanager.core import staging
    from dunamodmanager.gui.mod_details import pane as pane_module

    directory = tmp_path / "mod"
    directory.mkdir()
    (directory / ".dmm_staged").write_text("test.zip")
    (directory / "test.txt").write_text("payload")
    main_thread = threading.get_ident()
    original = pane_module.get_staged_entries_and_size
    scans = []

    def scan(path):
        assert threading.get_ident() != main_thread
        scans.append(path)
        return original(path)

    monkeypatch.setattr(staging, "get_mod_staging_dir", lambda *a, **kw: directory)
    monkeypatch.setattr(pane_module, "get_staged_entries_and_size", scan)
    pane = ModDetailsPane(manager=MagicMock(), is_popup=True)
    item = staged_item()
    pane.current_item = item
    try:
        pane.update_status_and_sizes(item)
        assert item.cached_staged_entries is None
        complete(queued_inspections.pop(0))
        assert item.cached_staged_entries == ["test.txt"]
        assert item.cached_staged_size == len("payload")
        assert pane._row_staged.get_activatable()
        assert scans == [directory]
        # A status-only transition preserves the inspected files and visible tree.
        widget = pane._file_widget
        item.update_file_status("test.zip", ModStatus.ENABLED)
        queued_inspections.clear()
        pane.update_status_and_sizes(item)
        complete(queued_inspections.pop(0))
        assert item.active_status == ModStatus.ENABLED
        assert scans == [directory]
        assert pane._file_widget is widget
        assert item.cached_staged_entries == ["test.txt"]
    finally:
        pane.cleanup()


@pytest.mark.parametrize("discard", ["clear", "cleanup", "version"])
def test_file_inspection_discards_stale_results(tmp_path, monkeypatch, queued_inspections, discard):
    from dunamodmanager.core import staging

    directory = tmp_path / "mod"
    directory.mkdir()
    (directory / ".dmm_staged").write_text("test.zip")
    (directory / "test.txt").write_text("payload")
    monkeypatch.setattr(staging, "get_mod_staging_dir", lambda *a, **kw: directory)
    pane = ModDetailsPane(manager=MagicMock(), is_popup=True)
    item = staged_item()
    pane.current_item = item
    try:
        pane.update_status_and_sizes(item)
        job = queued_inspections.pop(0)
        if discard == "clear":
            pane.bind_item(None)
        elif discard == "version":
            item.active_file_name = "replacement.zip"
        else:
            pane.cleanup()
        complete(job)
        assert item.cached_staged_entries is None
        assert pane._current_staging_dir is None
    finally:
        pane.cleanup()


def test_file_inspection_permission_failure_disables_file_actions(monkeypatch, queued_inspections):
    from dunamodmanager.core import staging

    def denied(*args, **kwargs):
        raise PermissionError("staging is inaccessible")

    monkeypatch.setattr(staging, "get_mod_staging_dir", denied)
    pane = ModDetailsPane(manager=MagicMock(), is_popup=True)
    item = staged_item()
    pane.current_item = item
    try:
        pane.update_status_and_sizes(item)
        complete(queued_inspections.pop(0))
        assert not pane._row_staged.get_activatable()
        assert not pane._row_archived.get_activatable()
        assert item.cached_staged_entries is None
    finally:
        pane.cleanup()


def test_configuration_discards_old_selection_and_handles_failure(queued_inspections):
    manager = MagicMock()
    manager.get_active_profile.return_value = None
    manager.resolve_staging_recipe.return_value = None
    manager.detect_variant_folders.return_value = []
    item = staged_item()
    section = ModConfigurationSection(manager, lambda: item, lambda: None)
    section.bind_item(item, "test_game")
    job = queued_inspections.pop(0)
    section.bind_item(None, "test_game")
    complete(job)
    assert not section.get_visible()
    assert item.cached_issues is None

    manager.resolve_staging_recipe.side_effect = PermissionError("recipe unavailable")
    section.bind_item(item, "test_game")
    complete(queued_inspections.pop(0))
    assert not section.get_visible()
    assert item.cached_issues is None


def test_watcher_does_not_attach_after_stop(tmp_path: Path, queued_inspections, monkeypatch):
    from gi.repository import Gio

    (tmp_path / "nested").mkdir()
    monitor_file = MagicMock()
    monkeypatch.setattr(Gio.File, "new_for_path", monitor_file)
    watcher = StagingWatcher(lambda *_: None)
    watcher.start_watching(tmp_path, "test_mod")
    job = queued_inspections.pop(0)
    watcher.stop_watching()
    complete(job)
    monitor_file.assert_not_called()


def test_archive_listing_is_deferred_to_worker(tmp_path, monkeypatch, queued_inspections):
    import zipfile

    from dunamodmanager.core.config import config
    from dunamodmanager.gui.mod_details import pane as pane_module

    archive = tmp_path / "test.zip"
    with zipfile.ZipFile(archive, "w") as writer:
        writer.writestr("folder/test.txt", "payload")
    monkeypatch.setattr(config, "get_game_download_dir", lambda _game: tmp_path)
    item = staged_item()
    item.update_file_status("test.zip", ModStatus.DOWNLOADED)
    main_thread = threading.get_ident()
    original = pane_module.get_archive_contents

    def inspect(path):
        assert threading.get_ident() != main_thread
        return original(path)

    monkeypatch.setattr(pane_module, "get_archive_contents", inspect)
    pane = ModDetailsPane(manager=MagicMock(), is_popup=True)
    pane.current_item = item
    try:
        pane.update_status_and_sizes(item)
        assert item.cached_archive_entries is None
        complete(queued_inspections.pop(0))
        assert item.cached_archive_entries == ["folder/test.txt"]
        assert pane._row_archived.get_activatable()
        assert not pane._row_staged.get_activatable()
    finally:
        pane.cleanup()


def test_configuration_database_inspection_runs_in_worker(queued_inspections):
    main_thread = threading.get_ident()
    manager = MagicMock()

    def profile(_game):
        assert threading.get_ident() != main_thread
        return {"profile_id": "test_profile", "name": "Test Profile"}

    manager.get_active_profile.side_effect = profile
    manager.resolve_staging_recipe.return_value = None
    manager.detect_variant_folders.return_value = []
    item = staged_item()
    item.cached_staged_entries = ["test.txt", "other.txt"]
    loaded_events = []
    section = ModConfigurationSection(
        manager,
        lambda: item,
        lambda: None,
        on_configuration_loaded=lambda it, rec, excl, staged: loaded_events.append(
            (it, rec, excl, staged)
        ),
    )
    try:
        section.bind_item(item, "test_game")
        manager.get_active_profile.assert_not_called()
        complete(queued_inspections.pop(0))
        assert section.get_sensitive()
        assert len(loaded_events) == 1
        assert loaded_events[0][0] is item
    finally:
        section.invalidate_pending()


def test_bind_item_renders_file_tree_once_and_defers_until_files_tab(
    tmp_path, monkeypatch, queued_inspections
):
    from dunamodmanager.core import staging
    from dunamodmanager.gui.mod_details.file_structure import FileStructureWidget

    directory = tmp_path / "large_mod"
    directory.mkdir()
    (directory / ".dmm_staged").write_text("test.zip")
    for idx in range(150):
        sub = directory / f"group_{idx // 15:02d}" / f"sub_{idx % 3:02d}"
        sub.mkdir(parents=True, exist_ok=True)
        (sub / f"asset_{idx:04d}.bin").write_bytes(b"data")

    monkeypatch.setattr(staging, "get_mod_staging_dir", lambda *a, **kw: directory)
    pane = ModDetailsPane(manager=MagicMock(), is_popup=True)
    render_calls = []
    orig_render = pane._render_file_tree

    def _spy_render(item_arg, entries, is_staged):
        render_calls.append((item_arg.mod_uid, len(entries), is_staged))
        return orig_render(item_arg, entries, is_staged)

    monkeypatch.setattr(pane, "_render_file_tree", _spy_render)
    item = staged_item()
    pane.current_item = item
    try:
        assert pane.view_stack.get_visible_child_name() == "info"
        pane.update_status_and_sizes(item)
        # Loading phase must not trigger a premature empty _render_file_tree call.
        assert render_calls == []
        complete(queued_inspections.pop(0))
        assert len(render_calls) == 1
        assert item.cached_staged_entries is not None
        assert len(item.cached_staged_entries) >= 150
        assert render_calls[0][1] == len(item.cached_staged_entries)
        assert pane.page_files.get_badge_number() == 150
        # Tree widgets remain deferred while user is on the Info tab.
        assert pane._file_widget is None

        # Switching to the Files tab materializes the capped initial file slice.
        pane.view_stack.set_visible_child_name("files")
        assert isinstance(pane._file_widget, FileStructureWidget)

        def _find_buttons(w):
            found = []
            if isinstance(w, Gtk.Button):
                found.append(w)
            ch = w.get_first_child()
            while ch is not None:
                found.extend(_find_buttons(ch))
                ch = ch.get_next_sibling()
            return found

        more_buttons = _find_buttons(pane._file_widget)
        assert len(more_buttons) == 1

        # Re-binding the now-cached item also calls _render_file_tree at most once.
        render_calls.clear()
        queued_inspections.clear()
        pane.update_status_and_sizes(item)
        complete(queued_inspections.pop(0))
        assert len(render_calls) <= 1
    finally:
        pane.cleanup()


def test_file_structure_widget_caps_500_files_and_lazy_expands_subtrees():
    from dunamodmanager.gui.mod_details.file_structure import FileStructureWidget

    paths = [f"assets/group_{i // 25:02d}/sub_{i % 5:02d}/file_{i:04d}.bin" for i in range(500)]
    widget = FileStructureWidget(paths)

    def _collect_expanders(w):
        found = []
        if isinstance(w, Gtk.Expander):
            found.append(w)
            ch = w.get_child()
            if ch is not None:
                found.extend(_collect_expanders(ch))
        ch = w.get_first_child()
        while ch is not None:
            found.extend(_collect_expanders(ch))
            ch = ch.get_next_sibling()
        return found

    def _find_more_btn(w):
        ch = w.get_first_child()
        while ch is not None:
            if isinstance(ch, Gtk.Button):
                return ch
            ch = ch.get_next_sibling()
        return None

    more_btn = _find_more_btn(widget)
    assert more_btn is not None
    # Clicking expand-all builds top-level folders and defers deeper subtrees lazily.
    more_btn.emit("clicked")
    assert _find_more_btn(widget) is None
    assert len(widget._deferred_subtrees) > 0

    widget.expand_all()
    assert len(widget._deferred_subtrees) == 0
    assert all(exp.get_expanded() for exp in _collect_expanders(widget))


def test_bind_item_none_clears_state_and_cover_paintable_when_collapsed(queued_inspections):
    from gi.repository import Gdk, GLib

    from dunamodmanager.core.models.recipe import RecipeType, StagingRecipe

    manager = MagicMock()
    manager.get_active_profile.return_value = {"id": "p1", "name": "Default"}
    manager.resolve_staging_recipe.return_value = StagingRecipe(
        game_id="test_game",
        mod_uid="00000000-0000-4000-8000-000000000001",
        recipe_type=RecipeType.FILE_FILTER,
        excluded_patterns=["a.txt"],
    )
    manager.detect_variant_folders.return_value = ["OptA"]

    outer = Gtk.Box()
    pane = ModDetailsPane(manager=manager, is_popup=False)
    outer.append(pane)
    outer.set_visible(False)

    item = staged_item()
    item.cached_staged_entries = ["a.txt", "b.txt"]
    try:
        pane.bind_item(item, force_rebuild=True)
        # Drain configuration inspection job while simulating a loaded cover texture.
        while queued_inspections:
            complete(queued_inspections.pop(0))
        tex = Gdk.MemoryTexture.new(
            2, 2, Gdk.MemoryFormat.R8G8B8A8, GLib.Bytes.new(b"\xff" * 16), 8
        )
        pane.cover_picture.set_paintable(tex)
        assert pane.current_item is item
        assert pane.cover_picture.get_paintable() is not None
        assert pane.config_section._current_item is item

        # Unbinding while ancestor is hidden must still release item, paintable, and config state.
        pane.bind_item(None)
        assert pane.current_item is None
        assert pane.cover_picture.get_paintable() is None
        assert pane.cover_stack.get_visible_child_name() == "placeholder"
        assert pane.config_section._current_item is None
        assert pane.config_section._active_recipe is None
        assert pane.config_section._excluded_file_paths == []
        assert pane._tree_excluded_entries == []
        assert pane._tree_pending_exclusions == set()
    finally:
        pane.cleanup()


def test_files_tab_replacement_reclaims_old_tree_and_preserves_config_switches(
    tmp_path, monkeypatch, queued_inspections
):
    import weakref

    from dunamodmanager.core import staging
    from dunamodmanager.gui.mod_details.file_structure import FileStructureWidget
    from tests.async_helpers import reclaim_weakrefs

    dir_a = tmp_path / "mod_a"
    dir_a.mkdir()
    (dir_a / ".dmm_staged").write_text("a.zip")
    for idx in range(150):
        sub = dir_a / f"group_{idx // 15:02d}" / f"sub_{idx % 3:02d}"
        sub.mkdir(parents=True, exist_ok=True)
        (sub / f"asset_{idx:04d}.bin").write_bytes(b"a")

    dir_b = tmp_path / "mod_b"
    dir_b.mkdir()
    (dir_b / ".dmm_staged").write_text("b.zip")
    (dir_b / "keep.txt").write_text("b")
    (dir_b / "exclude_me.txt").write_text("b")

    staging_map = {
        "00000000-0000-4000-8000-000000000011": dir_a,
        "00000000-0000-4000-8000-000000000012": dir_b,
    }
    monkeypatch.setattr(
        staging,
        "get_mod_staging_dir",
        lambda _game, mod_uid, *_a, **_kw: staging_map[mod_uid],
    )

    manager = MagicMock()
    manager.get_active_profile.return_value = {"profile_id": "p1", "name": "Default"}
    manager.resolve_staging_recipe.return_value = None
    manager.detect_variant_folders.return_value = []

    pane = ModDetailsPane(manager=manager, is_popup=True)
    window = Gtk.Window(child=pane)
    window.present()

    item_a = ModItem(
        mod_uid="00000000-0000-4000-8000-000000000011",
        title="Mod Alpha",
        files=[{"file_name": "a.zip", "status": ModStatus.DISABLED}],
        active_file_name="a.zip",
    )
    item_b = ModItem(
        mod_uid="00000000-0000-4000-8000-000000000012",
        title="Mod Beta",
        files=[{"file_name": "b.zip", "status": ModStatus.DISABLED}],
        active_file_name="b.zip",
    )

    try:
        pane.current_item = item_a
        pane.update_status_and_sizes(item_a)
        while queued_inspections:
            complete(queued_inspections.pop(0))

        # Switch to Files tab -> materializes 150-file capped tree.
        pane.view_stack.set_visible_child_name("files")
        assert isinstance(pane._file_widget, FileStructureWidget)
        first_widget_ref = weakref.ref(pane._file_widget)

        # Switch back to Info, then bind item_b -> previous tree is cleaned up and reclaimed.
        pane.view_stack.set_visible_child_name("info")
        pane.current_item = item_b
        pane.update_status_and_sizes(item_b)
        while queued_inspections:
            complete(queued_inspections.pop(0))

        reclaim_weakrefs(first_widget_ref)
        assert first_widget_ref() is None

        # Opening Files tab for item_b enables unified interactive file checkboxes
        pane.view_stack.set_visible_child_name("files")
        assert isinstance(pane._file_widget, FileStructureWidget)
        assert "exclude_me.txt" in pane._file_widget._file_checks
        check, _lbl = pane._file_widget._file_checks["exclude_me.txt"]
        check.set_active(False)
        assert pane._tree_pending_exclusions == {"exclude_me.txt"}
        assert pane._btn_apply_files.get_sensitive() is True
        # Toggling back on returns to clean saved state and disables Apply File Changes
        check.set_active(True)
        assert pane._tree_pending_exclusions == set()
        assert pane._btn_apply_files.get_sensitive() is False
    finally:
        pane.cleanup()
        window.destroy()
