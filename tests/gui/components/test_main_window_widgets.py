from pathlib import Path
from unittest.mock import MagicMock, patch

import gi
import pytest

gi.require_version("Adw", "1")

from gi.repository import Adw, GLib, Gtk  # type: ignore # noqa: E402

from dunamodmanager.core.config import config  # noqa: E402
from dunamodmanager.gui.main_window import MainWindow, ModItem  # noqa: E402
from tests.gui.identity_data import uid as fixture_uid  # noqa: E402


def test_file_icons_cover_common_staged_file_types() -> None:
    from dunamodmanager.gui import symbolic_icons as icons
    from dunamodmanager.gui.mod_details import get_file_icon_name

    assert get_file_icon_name("init.lua") == icons.SCRIPT_FILE
    assert get_file_icon_name("script.py") == icons.SCRIPT_FILE
    assert get_file_icon_name("config.json") == icons.STRUCTURED_FILE
    assert get_file_icon_name("settings.ini") == icons.SETTINGS_FILE
    assert get_file_icon_name("script.reds") == icons.SOURCE_FILE
    assert get_file_icon_name("mod.DLL") == icons.BINARY_FILE
    assert get_file_icon_name("mod.zip") == icons.ARCHIVE
    assert get_file_icon_name("texture.dds") == icons.IMAGE
    assert get_file_icon_name("readme.txt") == icons.TEXT_DOCUMENT
    assert get_file_icon_name("README") == icons.FILE


def test_file_structure_widget() -> None:
    """FileStructureWidget creates structured hierarchical rows."""
    from dunamodmanager.gui import symbolic_icons as icons
    from dunamodmanager.gui.mod_details import FileStructureWidget
    from tests.async_helpers import find_widgets

    paths = [
        "r6/scripts/SampleFeature/ApplyValues.reds",
        "r6/scripts/SampleFeature/Natives.reds",
        "r6/scripts/SampleFeature/config.reds",
    ]

    def _collect_texts(w) -> list[str]:
        texts: list[str] = []
        if isinstance(w, Gtk.Label):
            texts.append(w.get_text())
        if isinstance(w, Gtk.Expander):
            lbl = w.get_label_widget()
            if lbl:
                texts.extend(_collect_texts(lbl))
        child = w.get_first_child()
        while child:
            texts.extend(_collect_texts(child))
            child = child.get_next_sibling()
        return texts

    widget = FileStructureWidget(paths)
    text = " ".join(_collect_texts(widget))

    assert "r6" in text
    assert "scripts" in text
    assert "SampleFeature" in text
    assert "ApplyValues.reds" in text
    assert "Natives.reds" in text
    assert "config.reds" in text
    images = find_widgets(widget, Gtk.Image)
    assert any(image.get_icon_name() == icons.SOURCE_FILE for image in images)
    assert any(image.get_icon_name() == icons.FOLDER for image in images)

    # Empty paths
    empty_widget = FileStructureWidget([])
    empty_text = " ".join(_collect_texts(empty_widget))
    assert "No files found" in empty_text


def test_download_row_tooltips() -> None:
    """DownloadRow sets tooltips for truncated title and file name."""
    from dunamodmanager.core.downloader import DownloadJob
    from dunamodmanager.gui.downloads import DownloadRow

    job = DownloadJob(
        game_domain="test_game",
        mod_uid="0ac1a93e-5ca7-5688-ada8-f16e72c9ddc1",
        file_id="67890",
        url="https://example.com/mod.zip",
        title="Very Long Mod Title That Might Ellipsize",
        expected_filename="Very_Long_Filename_For_The_Mod_Package.zip",
    )
    row = DownloadRow(job)

    assert "Very Long Mod Title That Might Ellipsize" in (row.title_lbl.get_tooltip_text() or "")
    assert row.file_lbl.get_tooltip_text() == "Very_Long_Filename_For_The_Mod_Package.zip"

    # Test update
    job2 = DownloadJob(
        game_domain="test_game",
        mod_uid="0ac1a93e-5ca7-5688-ada8-f16e72c9ddc1",
        file_id="67890",
        url="https://example.com/mod.zip",
        title="Updated Title",
        expected_filename="Updated_File.zip",
    )
    row.update(job2)
    assert "Updated Title" in (row.title_lbl.get_tooltip_text() or "")
    assert row.file_lbl.get_tooltip_text() == "Updated_File.zip"


def test_logs_pane_soft_wrap() -> None:
    """LogsPane initializes and toggles soft wrapping mode."""
    import gi

    gi.require_version("Gtk", "4.0")
    from gi.repository import Gtk  # type: ignore

    from dunamodmanager.core.config import config
    from dunamodmanager.gui.logs_pane import LogsPane

    config.log_soft_wrap = True
    pane = LogsPane()
    assert pane.text_view.get_wrap_mode() == Gtk.WrapMode.WORD_CHAR

    pane.set_soft_wrap(False)
    assert pane.text_view.get_wrap_mode() == Gtk.WrapMode.NONE

    pane.set_soft_wrap(True)
    assert pane.text_view.get_wrap_mode() == Gtk.WrapMode.WORD_CHAR


def test_logs_pane_colored_log_levels() -> None:
    """LogsPane tags log level strings with corresponding colors."""
    import gi

    gi.require_version("Gtk", "4.0")
    from gi.repository import Gtk  # type: ignore

    from dunamodmanager.gui.logs_pane import LogsPane

    pane = LogsPane()
    buf = pane.text_view.get_buffer()
    tag_table = buf.get_tag_table()

    for level, tag_name in [
        ("DEBUG", "level_debug"),
        ("INFO", "level_info"),
        ("WARNING", "level_warning"),
        ("ERROR", "level_error"),
        ("CRITICAL", "level_critical"),
    ]:
        tag = tag_table.lookup(tag_name)
        assert tag is not None

        pane._append_log(f"2026-08-18 04:55:00 [{level}] test message")
        res = buf.get_start_iter().forward_search(f"[{level}]", Gtk.TextSearchFlags(0), None)
        assert res is not None
        m_start, _ = res
        assert m_start.has_tag(tag)


def test_setup_text_and_status_cells_attach_children() -> None:
    """Verify setup_text_cell and setup_status_cell attach required child widget hierarchy."""

    mock_manager = MagicMock()
    mock_manager.get_known_games.return_value = ["test_game"]
    mock_manager.get_local_mods.return_value = []

    with patch("dunamodmanager.gui.main_window.ModManager", return_value=mock_manager):
        win = MainWindow()

        # Text cell setup
        text_item = Gtk.ListItem()
        win.setup_text_cell(Gtk.SignalListItemFactory(), text_item, "title")
        t_box = text_item.get_child()
        assert t_box is not None

        # Status cell setup
        status_item = Gtk.ListItem()
        win.setup_status_cell(Gtk.SignalListItemFactory(), status_item)
        s_box = status_item.get_child()
        assert s_box is not None
        win.close()


def test_lazy_status_popup_creation() -> None:
    """Verify status cell does not construct menu during bind, but creates lazily on popup."""
    mock_manager = MagicMock()
    mock_manager.get_known_games.return_value = ["test_game"]
    mock_manager.get_local_mods.return_value = []

    with patch("dunamodmanager.gui.main_window.ModManager", return_value=mock_manager):
        win = MainWindow()
        status_item = Gtk.ListItem()
        win.setup_status_cell(Gtk.SignalListItemFactory(), status_item)

        mod = ModItem(
            mod_uid="08a14791-9e48-57c1-98f4-efb2b6df2c25",
            source="nexus",
            provider_mod_id="101",
            title="Test Mod",
            files=[{"file_name": "test.zip", "status": "Downloaded"}],
        )
        status_item.get_item = MagicMock(return_value=mod)  # type: ignore[method-assign]

        win.bind_status_cell(None, status_item)

        s_box = status_item.get_child()
        assert s_box is not None
        split_btn = s_box.get_first_child()
        assert isinstance(split_btn, Adw.SplitButton)

        # In bind_status_cell, menu model is NOT set to avoid expensive menu tree
        # building during scroll
        assert split_btn.get_menu_model() is None

        # When popup func is invoked (simulating click on arrow), menu is built
        c = split_btn.get_first_child()
        menu_btn = None
        while c:
            if isinstance(c, Gtk.MenuButton):
                menu_btn = c
                break
            c = c.get_next_sibling()

        assert menu_btn is not None
        win._create_status_popup(menu_btn, status_item)
        assert menu_btn.get_menu_model() is not None
        win.close()


def test_styles_css_disables_table_and_status_transitions() -> None:
    """Verify CSS explicitly disables transitions for table and status cells to prevent ghosting."""
    import re

    from dunamodmanager.gui.styles import _CSS

    clean_css = re.sub(r"/\*.*?\*/", "", _CSS, flags=re.DOTALL)
    blocks = re.findall(r"([^{}]+)\{([^{}]+)\}", clean_css)

    for target in (".status-cell-box", ".data-table"):
        target_blocks = [
            decl.strip() for sel, decl in blocks if any(target in s.strip() for s in sel.split(","))
        ]
        assert target_blocks, f"Expected CSS rule blocks for {target}"

        transitions = []
        for decl in target_blocks:
            for statement in decl.split(";"):
                if ":" in statement:
                    prop, _, val = statement.partition(":")
                    if prop.strip() == "transition":
                        transitions.append(val.strip())

        assert "none" in transitions, f"Expected {target} to have transition: none"
        assert all(t == "none" for t in transitions), (
            f"Expected all transitions for {target} to be none, got {transitions}"
        )


def test_lru_cache_file_structure(tmp_path: Path) -> None:
    """Validate archive caching and dynamic staged directory scanning."""
    import zipfile

    from dunamodmanager.core.utils.fs import get_directory_size
    from dunamodmanager.gui.mod_details import (
        _get_cached_archive_contents,
        get_archive_contents,
        get_staged_entries,
    )

    # 1. Archive caching
    zip_file = tmp_path / "test_mod.zip"
    with zipfile.ZipFile(zip_file, "w") as z:
        z.writestr("r6/scripts/test.reds", "content")
        z.writestr("README.txt", "docs")

    _get_cached_archive_contents.cache_clear()
    contents1 = get_archive_contents(zip_file)
    assert "r6/scripts/test.reds" in contents1
    assert _get_cached_archive_contents.cache_info().hits == 0

    contents2 = get_archive_contents(zip_file)
    assert contents2 == contents1
    assert _get_cached_archive_contents.cache_info().hits == 1

    # 2. Staged directory scanning
    staging_dir = tmp_path / "staging"
    sub_dir = staging_dir / "r6" / "scripts"
    sub_dir.mkdir(parents=True, exist_ok=True)
    (sub_dir / "test.reds").write_text("content", encoding="utf-8")

    staged1 = get_staged_entries(staging_dir)
    assert "r6/scripts/test.reds" in staged1

    size1 = get_directory_size(staging_dir)
    assert size1 == len("content")


def test_mod_item_cached_properties_and_update_from_dict() -> None:
    """ModItem precomputes active fields and updates in-place."""
    files = [
        {
            "file_name": "mod_v1.zip",
            "local_version": "1.0",
            "version": "1.0",
            "status": "Enabled",
            "is_outdated": False,
            "download_date": "2026-01-01",
        }
    ]
    item = ModItem(
        mod_uid="02556074-36ce-57c7-91cd-7115dcbe732a",
        source="nexus",
        provider_mod_id="500",
        title="Custom Mod",
        author="Modder",
        categories="Visuals",
        active_file_name="mod_v1.zip",
        files=files,
    )

    assert item.active_version == "1.0"
    assert item.active_status == "Enabled"
    assert item.is_outdated is False
    assert "custom mod" in item.search_index
    assert "visuals" in item.search_index

    # Update in-place
    updated_files = [
        {
            "file_name": "mod_v1.zip",
            "local_version": "1.0",
            "version": "2.0",
            "status": "Enabled",
            "is_outdated": True,
            "download_date": "2026-01-01",
        }
    ]
    item.update_from_dict(
        {
            "is_outdated": True,
            "files": updated_files,
        }
    )

    assert item.is_outdated is True
    assert item.active_upstream_version == "2.0"


def test_mod_item_status_update_reactivity() -> None:
    """ModItem updates active_status and fires notify when status changes."""
    from dunamodmanager.gui.models import ModItem

    files = [{"file_name": "mod_v1.zip", "status": "Downloaded", "version": "1.0"}]
    item = ModItem(
        mod_uid="08a14791-9e48-57c1-98f4-efb2b6df2c25",
        source="nexus",
        provider_mod_id="101",
        title="Test Mod",
        author="Author",
        files=files,
        active_file_name="mod_v1.zip",
    )
    assert item.active_status == "Downloaded"

    notified: list[str] = []
    item.connect(
        "notify::active-status",
        lambda obj, p: notified.append(obj.active_status),
    )

    item.update_file_status("mod_v1.zip", "Disabled")
    assert item.active_status == "Disabled"
    assert notified == ["Disabled"]

    item.update_file_status("mod_v1.zip", "Enabled")
    assert item.active_status == "Enabled"
    assert notified == ["Disabled", "Enabled"]

    item.update_file_status("mod_v1.zip", "Downloaded")
    assert item.active_status == "Downloaded"
    assert notified == ["Disabled", "Enabled", "Downloaded"]


def test_progressive_chunk_loading(test_plugin) -> None:
    """The startup load publishes an initial batch, then fills the library on idle."""
    from tests.async_helpers import run_in_background_sync, wait_until

    mock_manager = MagicMock()
    mods = [{"mod_uid": fixture_uid(i), "title": f"Mod {i}", "files": []} for i in range(120)]
    mock_manager.get_local_mods.return_value = mods

    with (
        patch("dunamodmanager.gui.main_window.ModManager", return_value=mock_manager),
        patch.object(MainWindow, "_refresh_game_list"),
        patch("dunamodmanager.gui.controllers.mod_sync.run_in_background", run_in_background_sync),
    ):
        win = MainWindow()
        try:
            assert mock_manager.get_local_mods.call_args.args[0] == test_plugin.game_id
            initial_count = win.list_store.get_n_items()
            assert 0 < initial_count < len(mods)
            wait_until(lambda: win.list_store.get_n_items() == len(mods))
            assert {win.list_store.get_item(index).mod_uid for index in range(len(mods))} == {
                mod["mod_uid"] for mod in mods
            }
        finally:
            win.destroy()


def test_summary_check_never_overrides_downloads_view_and_protocol_errors_respect_cleanup() -> None:
    """Async summary check stays off non-list views and protocol errors drop after teardown."""
    mock_manager = MagicMock()
    mock_manager.get_known_games.return_value = ["test_game"]
    mock_manager.get_local_mods.return_value = []
    mock_manager.db.get_installed_mod_summaries.return_value = [{"file_name": "mod.zip"}]

    deferred: list[tuple] = []

    def _defer(task, on_success=None, on_error=None, *, heavy=False):
        deferred.append((task, on_success, on_error))

    with (
        patch("dunamodmanager.gui.main_window.ModManager", return_value=mock_manager),
        patch("dunamodmanager.gui.main_window.run_in_background", side_effect=_defer),
    ):
        win = MainWindow()
        try:
            config.active_game_id = "test_game"
            win.current_game = "test_game"
            win.stack.set_visible_child_name("downloads")
            win._game_selection_seq = 1
            deferred.clear()

            win._schedule_summary_check_off_main("test_game", 1)
            assert len(deferred) == 1
            task, on_success, _ = deferred.pop()
            on_success(task())
            assert win.stack.get_visible_child_name() == "downloads"

            # Protocol error callbacks must not toast after _subscriptions_cleaned
            win.show_toast = MagicMock()
            win.handle_nxm_url("nxm://test_game/mods/10/files/20")
            assert len(deferred) == 1
            _t, _ok, on_err = deferred.pop()
            win._subscriptions_cleaned = True
            on_err(RuntimeError("network error"))
            win.show_toast.assert_not_called()
        finally:
            win.destroy()


def test_interrupted_troubleshooting_dialog_does_not_escape_plain_text() -> None:
    """Plain-text troubleshooting restore dialog renders punctuation without XML entity leaks."""
    from types import SimpleNamespace

    captured_kwargs: list[dict] = []
    fake_dialog = MagicMock()

    def _capture_dialog(**kwargs):
        captured_kwargs.append(kwargs)
        return fake_dialog

    fake_data = {
        "game_id": "test_game",
        "bisector": {"step_number": 2, "total_estimated_steps": 4, "stage": "Stage A & B's Check"},
    }
    fake_plugin = SimpleNamespace(display_name="Action & Adventure's Game", game_id="test_game")
    fake_win = SimpleNamespace(
        manager=MagicMock(), show_toast=MagicMock(), refresh_mods=MagicMock()
    )

    with (
        patch(
            "dunamodmanager.core.troubleshooting.persistence.list_saved_troubleshooting_sessions",
            return_value=[fake_data],
        ),
        patch(
            "dunamodmanager.gui.main_window.run_in_background",
            side_effect=lambda task, on_success=None, on_error=None, **_kw: (
                on_success(task()) if on_success else task()
            ),
        ),
        patch(
            "dunamodmanager.gui.main_window.plugin_registry.find_plugin",
            return_value=fake_plugin,
        ),
        patch("dunamodmanager.gui.main_window.Adw.AlertDialog", side_effect=_capture_dialog),
    ):
        MainWindow._check_interrupted_troubleshooting_session(fake_win)

    assert len(captured_kwargs) == 1
    body = captured_kwargs[0]["body"]
    assert "Action & Adventure's Game" in body
    assert "Stage A & B's Check" in body
    assert "&amp;" not in body
    assert "&apos;" not in body


def test_header_accessibility_paned_timers_and_game_card_context_triggers() -> None:
    """Header controls have accessible roles, paned timers clean up, and cards accept keys/touch."""
    from gi.repository import Gdk

    mock_manager = MagicMock()
    mock_manager.get_known_games.return_value = ["test_game"]
    mock_manager.get_local_mods.return_value = []
    mock_manager.get_profiles.return_value = [
        {"profile_id": "default", "name": "Default"},
        {"profile_id": "alt", "name": "Alt Loadout"},
    ]
    mock_manager.get_active_profile.return_value = {"profile_id": "default", "name": "Default"}

    with (
        patch("dunamodmanager.gui.main_window.ModManager", return_value=mock_manager),
        patch(
            "dunamodmanager.gui.main_window.run_in_background",
            side_effect=lambda task, on_success=None, on_error=None, *, heavy=False: (
                on_success(task()) if on_success else task()
            ),
        ),
    ):
        win = MainWindow()
        try:
            # Decorative glyph icons on primary controls use PRESENTATION role
            assert (
                win.add_mod_btn.get_child().get_accessible_role() == Gtk.AccessibleRole.PRESENTATION
            )
            assert (
                win.launch_game_btn.get_child().get_accessible_role()
                == Gtk.AccessibleRole.PRESENTATION
            )
            assert (
                win.profile_btn.get_child().get_accessible_role() == Gtk.AccessibleRole.PRESENTATION
            )
            assert (
                win.modlist_options_btn.get_child().get_accessible_role()
                == Gtk.AccessibleRole.PRESENTATION
            )
            for button in (win.sidebar_toggle_btn, win.preview_toggle_btn, win.filter_toggle_btn):
                assert button.get_child().get_accessible_role() == Gtk.AccessibleRole.PRESENTATION

            # Profile popover renders asynchronously and marks checkmarks decorative
            win.current_game = "test_game"
            win._populate_profile_popover(win.profile_btn)
            pop_box = win._profile_popover.get_child()
            assert pop_box is not None
            first_btn = pop_box.get_first_child()
            assert isinstance(first_btn, Gtk.Button)
            first_icon = first_btn.get_child().get_first_child()
            assert first_icon.get_accessible_role() == Gtk.AccessibleRole.PRESENTATION

            # Paned layout tracks and cancels GLib timeout and idle sources
            win._schedule_programmatic_position_reset()
            win._schedule_restore_details_position()
            assert getattr(win, "_programmatic_pos_reset_source_id", 0) != 0
            assert getattr(win, "_restore_details_idle_id", 0) != 0
            win._cleanup_sources()
            assert getattr(win, "_programmatic_pos_reset_source_id", 0) == 0
            assert getattr(win, "_restore_details_idle_id", 0) == 0

            # Active Game Card supports Menu, Shift+F10, and GestureLongPress
            config.active_game_id = "test_game"
            games_section = win.library_pane.games_section
            games_section.refresh_game_list(known_games=["test_game"])
            game_row = None
            child = games_section.nav_list.get_first_child()
            while child is not None:
                if getattr(child, "_is_game_row", False):
                    game_row = child
                    break
                child = child.get_next_sibling()
            assert game_row is not None
            connections = getattr(game_row, "_context_menu_connections", [])
            assert len(connections) == 4
            assert len({controller for controller, _handler_id in connections}) == 3

            with patch.object(games_section, "_show_game_context_menu") as mock_menu:
                assert (
                    games_section._on_game_row_key_pressed(
                        MagicMock(), Gdk.KEY_Menu, 0, Gdk.ModifierType(0), "test_game", game_row
                    )
                    is True
                )
                assert (
                    games_section._on_game_row_key_pressed(
                        MagicMock(),
                        Gdk.KEY_F10,
                        0,
                        Gdk.ModifierType.SHIFT_MASK,
                        "test_game",
                        game_row,
                    )
                    is True
                )
                assert (
                    games_section._on_game_row_key_pressed(
                        MagicMock(), Gdk.KEY_F10, 0, Gdk.ModifierType(0), "test_game", game_row
                    )
                    is False
                )
                games_section._on_game_row_long_pressed(
                    MagicMock(), 12.0, 24.0, "test_game", game_row
                )
                assert mock_menu.call_count == 3
        finally:
            win.destroy()


def test_sidebar_profile_split_button_actions_and_async_popover(monkeypatch) -> None:
    """Profile SplitButton opens Manage Profiles on click and keeps quick-switch popover open."""
    from gi.repository import Adw

    mock_manager = MagicMock()
    mock_manager.get_known_games.return_value = ["test_game"]
    mock_manager.get_local_mods.return_value = []
    mock_manager.get_profiles.return_value = [
        {"profile_id": "default", "name": "Default"},
        {"profile_id": "alt", "name": "Alt Loadout"},
    ]
    mock_manager.get_active_profile.return_value = {"profile_id": "default", "name": "Default"}

    pending_callbacks = []

    def _deferred_run_in_background(task, on_success=None, on_error=None, **_kw):
        result = task()
        if on_success is not None:
            pending_callbacks.append((on_success, result))

    monkeypatch.setattr(config, "active_game_id", "test_game")

    with (
        patch("dunamodmanager.gui.main_window.ModManager", return_value=mock_manager),
        patch(
            "dunamodmanager.gui.main_window.run_in_background",
            side_effect=_deferred_run_in_background,
        ),
    ):
        win = MainWindow()
        try:
            assert isinstance(win.profile_btn, Adw.SplitButton)
            assert not win.profile_btn.has_css_class("suggested-action")

            win.current_game = "test_game"
            win.library_pane.games_section.refresh_game_list(known_games=["test_game"])
            # Bypass the headless window stubs so GTK can manage popover focus.
            from tests.async_helpers import wait_until

            Gtk.Widget.set_visible(win, True)
            wait_until(win.get_mapped)
            ctx = GLib.MainContext.default()
            while ctx.pending():
                ctx.iteration(False)

            pending_callbacks.clear()
            assert win.profile_btn.get_parent() is not None

            # Primary button click opens Manage Profiles dialog
            with patch.object(win, "_on_open_profiles_dialog") as mock_open_profiles:
                win.profile_btn.emit("clicked")
                mock_open_profiles.assert_called_once_with(None, None)

            # Dropdown chevron opens popover and triggers async population
            win.profile_btn.popup()
            wait_until(lambda: win._profile_popover.get_visible() and len(pending_callbacks) == 1)

            assert win._profile_popover.get_visible() is True
            assert len(pending_callbacks) == 1

            # Completing the async profile fetch keeps the popover open with profiles,
            # horizontal separator, and Add Profile (without redundant Manage Profiles item)
            on_success, result = pending_callbacks.pop()
            on_success(result)
            while ctx.pending():
                ctx.iteration(False)

            assert win._profile_popover.get_visible() is True

            pop_box = win._profile_popover.get_child()
            assert pop_box is not None
            children = []
            child = pop_box.get_first_child()
            while child is not None:
                children.append(child)
                child = child.get_next_sibling()

            assert len(children) == 4
            assert isinstance(children[0], Gtk.Button)
            assert isinstance(children[1], Gtk.Button)
            assert isinstance(children[2], Gtk.Separator)
            assert children[2].get_orientation() == Gtk.Orientation.HORIZONTAL
            assert isinstance(children[3], Gtk.Button)

            # Active profile shows only the green dot (no redundant "Active" text pill)
            from dunamodmanager.gui import symbolic_icons as icons

            active_row_box = children[0].get_child()
            active_icon = active_row_box.get_first_child()
            assert isinstance(active_icon, Gtk.Image)
            assert active_icon.get_icon_name() == icons.ACTIVE_PROFILE
            assert active_icon.has_css_class("success")
            assert active_icon.get_opacity() == 1.0
            active_name_lbl = active_icon.get_next_sibling()
            assert isinstance(active_name_lbl, Gtk.Label)
            assert active_name_lbl.get_next_sibling() is None

            inactive_icon = children[1].get_child().get_first_child()
            assert isinstance(inactive_icon, Gtk.Image)
            assert inactive_icon.get_opacity() == 0.0

            # Previewing an inactive profile shows the eye icon on the viewed row
            # while keeping the green dot on the active row
            win._profile_popover.popdown()
            win.viewed_profile_id = "alt"
            win.profile_btn.popup()
            while ctx.pending():
                ctx.iteration(False)
            on_success, result = pending_callbacks.pop()
            on_success(result)
            while ctx.pending():
                ctx.iteration(False)

            pop_box = win._profile_popover.get_child()
            first_row = pop_box.get_first_child()
            second_row = first_row.get_next_sibling()
            assert first_row.get_child().get_first_child().get_icon_name() == icons.ACTIVE_PROFILE
            assert first_row.get_child().get_first_child().has_css_class("success")
            viewed_icon = second_row.get_child().get_first_child()
            assert viewed_icon.get_icon_name() == icons.VIEW_PROFILE
            assert viewed_icon.get_opacity() == 1.0
        finally:
            win.destroy()


pytestmark = pytest.mark.usefixtures("test_plugin")
