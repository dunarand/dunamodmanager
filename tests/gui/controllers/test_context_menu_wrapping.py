"""Rendered menu widths and activation for dynamic action labels."""

from types import SimpleNamespace

import gi
import pytest

from dunamodmanager.core.i18n import translate
from dunamodmanager.core.plugins.models import LaunchTarget
from dunamodmanager.core.plugins.registry import plugin_registry
from dunamodmanager.gui.menus import build_game_context_menu, build_mod_context_menu
from dunamodmanager.gui.models import ModItem
from dunamodmanager.gui.styles import apply_app_css
from dunamodmanager.gui.views.mod_column_view import ModColumnView
from tests.async_helpers import find_widgets, wait_until

gi.require_version("Gtk", "4.0")
from gi.repository import Gio, GLib, Gtk  # noqa: E402


@pytest.fixture
def menu_host():
    apply_app_css()
    window = Gtk.Window(default_width=800, default_height=600)
    anchor = Gtk.Box()
    window.set_child(anchor)
    actions = Gio.SimpleActionGroup()
    window.insert_action_group("win", actions)
    Gtk.Widget.set_visible(window, True)
    try:
        wait_until(lambda: anchor.get_mapped() and anchor.get_width() > 0)
        yield window, anchor, actions
    finally:
        window.destroy()


def record_action(actions, name, signature):
    action = Gio.SimpleAction.new(name, GLib.VariantType.new(signature))
    targets = []
    action.connect("activate", lambda _action, target: targets.append(target.unpack()))
    actions.add_action(action)
    return action, targets


def action_buttons(menu, action):
    return [
        widget
        for widget in find_widgets(menu, Gtk.Button)
        if widget.get_action_name() == f"win.{action}"
    ]


@pytest.mark.parametrize("long_translation", [False, True], ids=["default", "long-translation"])
def test_game_menu_width_is_independent_of_launch_target_names(
    menu_host, monkeypatch, long_translation
):
    window, anchor, actions = menu_host
    _, targets = record_action(actions, "launch_game_with_target", "(ss)")
    submenu_key = "ui.menus.game.launch_with"
    submenu_title = translate(submenu_key)
    if long_translation:
        submenu_title = "Choose an alternative way to launch the game"
        monkeypatch.setattr(
            "dunamodmanager.gui.menus.game_context_menu.translate",
            lambda key: submenu_title if key == submenu_key else translate(key),
        )
    short_names = ["Standard", "Alternative"]
    long_name = "Alternative renderer (skip launcher) <extra> & " + "X" * 64
    cases = (
        (short_names[:1], [short_names[0], long_name])
        if long_translation
        else (short_names[:1], short_names, [short_names[0], long_name])
    )
    widths = []
    for index, names in enumerate(cases):
        game_id = f"test_game_{index}"
        launch_targets = [
            LaunchTarget(id=str(target_index), name=name, runner="steam")
            for target_index, name in enumerate(names)
        ]
        plugin = SimpleNamespace(
            domain_name=game_id,
            nexus_domain=game_id,
            thunderstore_community=None,
            get_effective_launch_targets=lambda: launch_targets,
        )
        monkeypatch.setattr(plugin_registry, "find_plugin", lambda _game_id: plugin)
        menu = build_game_context_menu(window, game_id, (200, 200), anchor)
        try:
            menu.popup()
            wait_until(lambda: menu.get_mapped() and menu.get_height() > 0)
            widths.append(menu.get_width())
            if len(names) == 1:
                assert not action_buttons(menu, "launch_game_with_target")
                continue

            main_height = menu.get_height()
            menu.set_property("visible-submenu", submenu_title)
            first, last = action_buttons(menu, "launch_game_with_target")
            label = last.get_child()
            # The shorter submenu must settle into less space than the main menu.
            wait_until(
                lambda: (
                    label.get_mapped() and label.get_width() > 0 and menu.get_height() < main_height
                )
            )
            submenu_height = menu.measure(Gtk.Orientation.VERTICAL, menu.get_width()).natural
            assert submenu_height < main_height
            assert menu.get_width() == widths[-1]
            assert first.get_child().get_layout().get_line_count() == 1
            assert label.get_layout().get_text() == names[-1]
            assert not label.get_layout().is_ellipsized()
            if names[-1] == long_name:
                assert label.get_layout().get_line_count() > 1
                assert last.grab_focus()
                assert last.activate()
                wait_until(lambda: targets == [(game_id, "1")] and not menu.get_visible())
        finally:
            menu.popdown()
            if menu.get_parent() is not None:
                menu.unparent()

    assert all(width == widths[0] for width in widths)


@pytest.mark.parametrize("version_menu", [True, False], ids=["versions", "tags"])
def test_wrapped_mod_submenu_dispatches_its_original_target(menu_host, version_menu):
    window, anchor, actions = menu_host
    long_name = "A long label containing <markup> & " + "X" * 64
    item = ModItem(
        mod_uid="test_mod",
        title="Test mod",
        active_file_name="first.zip",
        files=[
            {"file_name": "first.zip", "local_version": "1.0", "status": "Downloaded"},
            {"file_name": "second.zip", "local_version": long_name, "status": "Downloaded"},
        ],
        user_tags=[{"name": long_name}],
    )
    if version_menu:
        selected = [item]
        action_name = "set_active_version"
        signature = "(ss)"
        expected_target = item.group_id, "second.zip"
    else:
        selected = [item, ModItem(mod_uid="other_mod")]
        action_name = "batch_remove_tags_mod"
        signature = "s"
        expected_target = long_name

    action, targets = record_action(actions, action_name, signature)
    menu = build_mod_context_menu(window, selected, item, "test_game", (200, 200), anchor)
    try:
        menu.popup()
        wait_until(menu.get_mapped)
        button = next(
            row
            for row in action_buttons(menu, action_name)
            if row.get_action_target_value().unpack() == expected_target
        )
        submenu = button.get_ancestor(Gtk.PopoverMenu)
        assert submenu is not menu
        submenu.get_parent().emit("clicked")
        label = button.get_child()
        wait_until(lambda: label.get_mapped() and label.get_width() > 0)
        assert long_name in label.get_layout().get_text()
        assert label.get_layout().get_line_count() > 1
        assert not label.get_layout().is_ellipsized()
        action.set_enabled(False)
        assert not button.is_sensitive()
        action.set_enabled(True)
        assert button.grab_focus()
        assert button.activate()
        wait_until(lambda: targets == [expected_target] and not menu.get_visible())
    finally:
        menu.popdown()
        if menu.get_parent() is not None:
            menu.unparent()


def dispatch_idle_barrier():
    completed = []

    def mark_dispatched():
        completed.append(True)
        return GLib.SOURCE_REMOVE

    GLib.idle_add(mark_dispatched)
    wait_until(lambda: bool(completed))


@pytest.mark.parametrize("version_menu", [True, False], ids=["versions", "tags"])
def test_reused_mod_menu_preserves_surface_and_refreshes_action_targets(menu_host, version_menu):
    window, anchor, actions = menu_host
    action_name = "set_active_version" if version_menu else "batch_remove_tags_mod"
    _, targets = record_action(actions, action_name, "(ss)" if version_menu else "s")
    menu = Gtk.PopoverMenu.new_from_model_full(Gio.Menu.new(), Gtk.PopoverMenuFlags.NESTED)
    surface = None
    expected_targets = []
    try:
        for index in range(3):
            tag = f"Synthetic tag {index}"
            item = ModItem(
                mod_uid=f"test_mod_{index}",
                title=f"Synthetic mod {index}",
                active_file_name="first.zip",
                files=[
                    {"file_name": "first.zip", "local_version": "1", "status": "Downloaded"},
                    {"file_name": "second.zip", "local_version": "2", "status": "Downloaded"},
                ],
                user_tags=[{"name": tag}],
            )
            selected = [item] if version_menu else [item, ModItem(mod_uid="other_mod")]
            expected = (item.group_id, "second.zip") if version_menu else tag
            build_mod_context_menu(
                window, selected, item, "test_game", (200, 200), anchor, popover=menu
            )
            menu.popup()
            wait_until(menu.get_mapped)
            if surface is None:
                surface = menu.get_surface()
                assert surface is not None
            assert menu.get_surface() == surface
            buttons = action_buttons(menu, action_name)
            assert {button.get_action_target_value().unpack() for button in buttons} == (
                {(item.group_id, "first.zip"), expected} if version_menu else {expected}
            )
            button = next(
                button
                for button in buttons
                if button.get_action_target_value().unpack() == expected
            )
            submenu = button.get_ancestor(Gtk.PopoverMenu)
            submenu.get_parent().emit("clicked")
            wait_until(button.get_mapped)
            assert button.activate()
            expected_targets.append(expected)
            wait_until(lambda: targets == expected_targets and not menu.get_visible())
            dispatch_idle_barrier()
            assert menu.get_parent() == anchor
            assert menu.get_realized()
            assert menu.get_surface() == surface

        # An empty selection must not leave a previous mod's actions available.
        build_mod_context_menu(window, [], None, "test_game", (200, 200), anchor, popover=menu)
        assert menu.get_menu_model().get_n_items() == 0
        assert not action_buttons(menu, action_name)
        assert targets == expected_targets
    finally:
        menu.popdown()
        if menu.get_parent() is not None:
            menu.unparent()


def test_mod_view_retains_closed_popup_until_teardown(menu_host):
    window, anchor, _actions = menu_host
    view = ModColumnView(window=window)
    anchor.append(view)
    items = [
        ModItem(
            mod_uid=f"test_mod_{index}",
            title=f"Synthetic mod {index}",
            active_file_name="mod.zip",
            files=[{"file_name": "mod.zip", "status": "Downloaded"}],
        )
        for index in range(2)
    ]
    view.populate_items(items, progressive=False)
    wait_until(lambda: view.column_view.get_mapped() and view.column_view.get_width() > 0)
    menu = None
    surface = None
    try:
        for item in items:
            position = next(
                index
                for index in range(view.selection_model.get_n_items())
                if view.selection_model.get_item(index) is item
            )
            list_item = SimpleNamespace(get_item=lambda: item, get_position=lambda: position)
            view.on_right_click(list_item, coords=(30, 30))
            attached = [
                widget
                for widget in find_widgets(view, Gtk.PopoverMenu)
                if widget.get_parent() == view
            ]
            assert len(attached) == 1
            if menu is None:
                menu = attached[0]
            assert attached == [menu]
            wait_until(menu.get_mapped)
            if surface is None:
                surface = menu.get_surface()
                assert surface is not None
            view._dismiss_context_menu()
            wait_until(lambda: not menu.get_visible())
            dispatch_idle_barrier()
            assert menu.get_parent() == view
            assert menu.get_surface() == surface

        view._on_view_destroy()
        assert menu.get_parent() is None
        assert menu.get_surface() is None
        view._on_view_destroy()
    finally:
        view._on_view_destroy()
        anchor.remove(view)


def test_reused_game_menu_preserves_surface_and_refreshes_targets(menu_host, monkeypatch):
    window, anchor, actions = menu_host
    _, targets = record_action(actions, "launch_game_with_target", "(ss)")
    menu = Gtk.PopoverMenu.new_from_model(Gio.Menu.new())
    surface = None
    expected_targets = []
    try:
        for index, target_names in enumerate(
            (["Standard", "Alternative"], ["Standard"], ["Standard", "Direct"])
        ):
            game_id = f"test_game_{index}"
            launch_targets = [
                LaunchTarget(id=str(i), name=name, runner="steam")
                for i, name in enumerate(target_names)
            ]
            plugin = SimpleNamespace(
                domain_name=game_id,
                nexus_domain=game_id,
                thunderstore_community=None,
                get_effective_launch_targets=lambda lt=launch_targets: lt,
            )
            monkeypatch.setattr(plugin_registry, "find_plugin", lambda _gid, p=plugin: p)
            build_game_context_menu(window, game_id, (150, 150), anchor, popover=menu)
            menu.popup()
            wait_until(menu.get_mapped)
            if surface is None:
                surface = menu.get_surface()
                assert surface is not None
            assert menu.get_surface() == surface
            buttons = action_buttons(menu, "launch_game_with_target")
            if len(target_names) > 1:
                menu.set_property("visible-submenu", translate("ui.menus.game.launch_with"))
                target_btn = buttons[-1]
                wait_until(target_btn.get_mapped)
                assert target_btn.activate()
                expected_targets.append((game_id, "1"))
                wait_until(lambda: targets == expected_targets and not menu.get_visible())
            else:
                assert not buttons
                menu.popdown()
                wait_until(lambda: not menu.get_visible())
            dispatch_idle_barrier()
            assert menu.get_parent() == anchor
            assert menu.get_realized()
            assert menu.get_surface() == surface
    finally:
        menu.popdown()
        if menu.get_parent() is not None:
            menu.unparent()


def test_game_switcher_retains_popover_across_favorite_relayout_and_teardown(
    menu_host, monkeypatch
):
    from unittest.mock import MagicMock

    from dunamodmanager.gui.game_switcher.pane import GameCard, GameSwitcherPane

    window, anchor, _actions = menu_host
    monkeypatch.setattr(
        "dunamodmanager.gui.game_switcher.pane.run_in_background", lambda *a, **k: None
    )
    window.manager = MagicMock()
    window.manager.db.get_game_loadout_metrics.return_value = None
    window.manager.db.get_installed_mod_summaries.return_value = []
    pane = GameSwitcherPane(window)
    pane._cards = [
        GameCard(pane=pane, game_id="test_game_a", display_name="Alpha Game", load_cover=False),
        GameCard(pane=pane, game_id="test_game_b", display_name="Beta Game", load_cover=False),
    ]
    anchor.append(pane)
    wait_until(lambda: pane.get_mapped() and pane.get_width() > 0)
    assert pane.activate_action("games_view.view_mode", GLib.Variant.new_string("list"))

    try:
        list_row = pane._cards[1].get_list_row()
        more_btn = next(w for w in find_widgets(list_row, Gtk.Button) if w.get_tooltip_text())
        wait_until(more_btn.get_mapped)
        more_btn.emit("clicked")
        menu = pane._game_context_popover
        assert menu is not None
        assert menu.get_parent() is pane
        wait_until(menu.get_mapped)
        surface = menu.get_surface()
        assert surface is not None

        # Toggling favorite triggers a synchronous _relayout() removing list rows;
        # the pane-owned popover must stay parented with its native surface intact.
        assert pane.activate_action(
            "games_view.toggle_favorite", GLib.Variant.new_string("test_game_b")
        )
        wait_until(lambda: not menu.get_visible())
        dispatch_idle_barrier()
        assert menu.get_parent() is pane
        assert menu.get_surface() == surface
        assert "test_game_b" in pane._favorites

        # Switching view mode preserves section 0 (_mode_choices) in the view options menu.
        mode_section_before = pane._layout_menu.get_item_link(0, "section")
        pane.activate_action("games_view.view_mode", GLib.Variant.new_string("grid"))
        assert pane._layout_menu.get_item_link(0, "section") == mode_section_before
        assert pane._layout_menu.get_n_items() == 3

        # Opening from a grid card reuses the same popover and surface.
        wait_until(pane._cards[0].get_mapped)
        pane._cards[0]._show_context_menu(coords=(10.0, 10.0))
        wait_until(menu.get_mapped)
        assert pane._game_context_popover is menu
        assert menu.get_surface() == surface

        pane._on_destroy()
        assert menu.get_parent() is None
        assert menu.get_surface() is None
        pane._on_destroy()
    finally:
        pane._on_destroy()
        if pane.get_parent() is anchor:
            anchor.remove(pane)


def test_games_section_retains_popover_across_sidebar_refreshes(menu_host, monkeypatch):
    from unittest.mock import MagicMock

    from dunamodmanager.core.config import config
    from dunamodmanager.gui.library_pane.games_section import GamesSection

    window, anchor, _actions = menu_host
    monkeypatch.setattr(
        "dunamodmanager.gui.library_pane.games_section.run_in_background", lambda *a, **k: None
    )
    monkeypatch.setattr(config, "get_active_game_id", lambda: "test_game_sidebar")
    window.manager = MagicMock()
    window._is_initializing_games = False

    container = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
    nav_list = Gtk.ListBox()
    container.append(nav_list)
    anchor.append(container)
    section = GamesSection(window=window, nav_list=nav_list)
    section.refresh_game_list(known_games=["test_game_sidebar"])
    wait_until(lambda: container.get_mapped() and nav_list.get_width() > 0)

    try:
        game_row = None
        child = nav_list.get_first_child()
        while child is not None:
            if getattr(child, "_is_game_row", False):
                game_row = child
                break
            child = child.get_next_sibling()
        assert game_row is not None

        section._show_game_context_menu("test_game_sidebar", game_row, coords=(10.0, 10.0))
        menu = section._game_context_popover
        assert menu is not None
        assert menu.get_parent() is container
        wait_until(menu.get_mapped)
        surface = menu.get_surface()
        assert surface is not None

        # Refreshing the sidebar game list must hide, not unparent, the retained popover.
        section.refresh_game_list(known_games=["test_game_sidebar"])
        wait_until(lambda: not menu.get_visible())
        dispatch_idle_barrier()
        assert menu.get_parent() is container
        assert menu.get_surface() == surface

        section.cleanup()
        assert menu.get_parent() is None
        assert menu.get_surface() is None
        section.cleanup()
    finally:
        section.cleanup()
        if container.get_parent() is anchor:
            anchor.remove(container)


def test_button_menu_updates_preserve_popover_surface_and_wrapping_targets(menu_host):
    from gi.repository import Adw

    from dunamodmanager.gui.menus.wrapping import (
        append_wrapping_menu_item,
        set_wrapping_menu_model,
        update_button_menu_model,
    )

    window, anchor, actions = menu_host
    _, targets = record_action(actions, "select_launch_target", "(ss)")

    split_btn = Adw.SplitButton(child=Gtk.Label(label="Launch"))
    menu_btn = Gtk.MenuButton(label="More")
    anchor.append(split_btn)
    anchor.append(menu_btn)
    wait_until(lambda: split_btn.get_mapped() and menu_btn.get_mapped())

    try:
        m1 = Gio.Menu.new()
        append_wrapping_menu_item(
            m1, "Target A", "win.select_launch_target", GLib.Variant("(ss)", ("g1", "a"))
        )
        set_wrapping_menu_model(split_btn, m1)
        split_pop = split_btn.get_popover()
        assert isinstance(split_pop, Gtk.PopoverMenu)
        split_pop.popup()
        wait_until(split_pop.get_mapped)
        split_surface = split_pop.get_surface()
        assert split_surface is not None
        split_pop.popdown()
        wait_until(lambda: not split_pop.get_visible())

        m2 = Gio.Menu.new()
        append_wrapping_menu_item(
            m2, "Target B", "win.select_launch_target", GLib.Variant("(ss)", ("g1", "b"))
        )
        append_wrapping_menu_item(
            m2, "Target C", "win.select_launch_target", GLib.Variant("(ss)", ("g1", "c"))
        )
        set_wrapping_menu_model(split_btn, m2)
        assert split_btn.get_popover() is split_pop
        assert split_pop.get_surface() == split_surface
        split_pop.popup()
        wait_until(split_pop.get_mapped)
        buttons = action_buttons(split_pop, "select_launch_target")
        assert {btn.get_action_target_value().unpack() for btn in buttons} == {
            ("g1", "b"),
            ("g1", "c"),
        }
        assert buttons[-1].activate()
        wait_until(lambda: targets == [("g1", "c")] and not split_pop.get_visible())
        assert split_pop.get_surface() == split_surface

        ov1 = Gio.Menu.new()
        ov1.append("Open", "win.open")
        update_button_menu_model(menu_btn, ov1)
        ov_pop = menu_btn.get_popover()
        assert isinstance(ov_pop, Gtk.PopoverMenu)
        ov_pop.popup()
        wait_until(ov_pop.get_mapped)
        ov_surface = ov_pop.get_surface()
        assert ov_surface is not None
        ov_pop.popdown()
        wait_until(lambda: not ov_pop.get_visible())

        ov2 = Gio.Menu.new()
        ov2.append("Open", "win.open")
        ov2.append("Reset", "win.reset")
        update_button_menu_model(menu_btn, ov2)
        assert menu_btn.get_popover() is ov_pop
        assert ov_pop.get_surface() == ov_surface
        assert menu_btn.get_menu_model().get_n_items() == 2
    finally:
        anchor.remove(split_btn)
        anchor.remove(menu_btn)


def test_games_section_preserves_sidebar_split_button_surfaces_across_refreshes(
    menu_host, monkeypatch
):
    from unittest.mock import MagicMock

    from gi.repository import Adw

    from dunamodmanager.core.config import config
    from dunamodmanager.gui.library_pane.games_section import GamesSection

    window, anchor, _actions = menu_host
    monkeypatch.setattr(
        "dunamodmanager.gui.library_pane.games_section.run_in_background", lambda *a, **k: None
    )
    active_game = ["test_game_one"]
    monkeypatch.setattr(config, "get_active_game_id", lambda: active_game[0])
    window.manager = MagicMock()
    window._is_initializing_games = False

    launch_menu = Gio.Menu.new()
    launch_menu.append("Default Target", "win.select_launch_target")
    window.launch_game_btn = Adw.SplitButton(
        child=Gtk.Label(label="Play"),
        menu_model=launch_menu,
    )
    profile_pop = Gtk.Popover(child=Gtk.Label(label="Default"))
    window.profile_btn = Adw.SplitButton(
        child=Gtk.Label(label="Profile"),
        popover=profile_pop,
    )

    container = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
    nav_list = Gtk.ListBox()
    container.append(nav_list)
    anchor.append(container)
    section = GamesSection(window=window, nav_list=nav_list)
    section.refresh_game_list(known_games=["test_game_one", "test_game_two"])
    wait_until(lambda: window.launch_game_btn.get_mapped() and window.profile_btn.get_mapped())

    try:
        launch_pop = window.launch_game_btn.get_popover()
        assert isinstance(launch_pop, Gtk.PopoverMenu)
        launch_pop.popup()
        wait_until(launch_pop.get_mapped)
        launch_surface = launch_pop.get_surface()
        assert launch_surface is not None
        launch_pop.popdown()
        wait_until(lambda: not launch_pop.get_visible())

        profile_pop.popup()
        wait_until(profile_pop.get_mapped)
        profile_surface = profile_pop.get_surface()
        assert profile_surface is not None
        profile_pop.popdown()
        wait_until(lambda: not profile_pop.get_visible())

        actions_box = window.launch_game_btn.get_parent()
        assert actions_box is not None

        # Same-game refresh (e.g. plugin save) must keep both buttons mounted and realized.
        section.refresh_game_list(known_games=["test_game_one", "test_game_two"])
        dispatch_idle_barrier()
        assert window.launch_game_btn.get_parent() is actions_box
        assert window.profile_btn.get_parent() is actions_box
        assert launch_pop.get_surface() == launch_surface
        assert profile_pop.get_surface() == profile_surface

        # Switching active game also updates the row in place without unrealizing popovers.
        active_game[0] = "test_game_two"
        section.refresh_game_list(known_games=["test_game_one", "test_game_two"])
        dispatch_idle_barrier()
        assert window.launch_game_btn.get_parent() is actions_box
        assert window.profile_btn.get_parent() is actions_box
        assert launch_pop.get_surface() == launch_surface
        assert profile_pop.get_surface() == profile_surface
        assert getattr(section._game_row, "game_id", None) == "test_game_two"

        # Detaching a focused sidebar split button during teardown must clear focus first
        # so GTK 4.14 / libadwaita 1.5 do not retain FOCUS_WITHIN until disposal.
        launch_menu_btn = next(w for w in find_widgets(window.launch_game_btn, Gtk.MenuButton))
        launch_menu_btn.grab_focus()
        section.cleanup()
        assert window.launch_game_btn.get_parent() is None
        assert not (window.launch_game_btn.get_state_flags() & Gtk.StateFlags.FOCUS_WITHIN)
    finally:
        section.cleanup()
        if container.get_parent() is anchor:
            anchor.remove(container)


def test_mod_view_status_popover_survives_row_filter_teardown(menu_host, caplog):
    from dunamodmanager.gui.menus.wrapping import COMPACT_MENU_CLASS

    window, anchor, actions = menu_host
    _, unstaged = record_action(actions, "unstage_mod", "s")
    view = ModColumnView(window=window)

    # Opening status menu while unmapped must be a safe no-op and reset button state.
    unmapped_btn = Gtk.MenuButton()
    unmapped_btn.set_active(True)
    item = ModItem(
        mod_uid="test_mod_status",
        title="Synthetic Status Mod",
        active_file_name="mod-v1.zip",
        active_status="Enabled",
        files=[
            {"file_name": "mod-v1.zip", "local_version": "1.0", "status": "Enabled"},
            {"file_name": "mod-v2.zip", "local_version": "2.0", "status": "Downloaded"},
        ],
    )
    assert view.open_status_menu(unmapped_btn, item, "Enabled") is None
    assert not unmapped_btn.get_active()

    anchor.append(view)
    view.populate_items([item], progressive=False)
    wait_until(lambda: view.column_view.get_mapped() and view.column_view.get_width() > 0)

    try:
        menu_buttons = find_widgets(view.column_view, Gtk.MenuButton)
        assert menu_buttons
        status_menu_btn = menu_buttons[0]
        status_menu_btn.popup()

        popover = view._status_popover
        assert popover is not None
        assert popover.get_parent() is view
        wait_until(popover.get_mapped)
        surface = popover.get_surface()
        assert surface is not None
        assert popover.has_css_class(COMPACT_MENU_CLASS)

        # Reopening the same multi-version mod's cached menu preserves wrapping rows and CSS.
        popover.popdown()
        wait_until(lambda: not popover.get_visible())
        caplog.clear()
        status_menu_btn.popup()
        wait_until(popover.get_mapped)
        assert popover.get_surface() == surface
        assert popover.has_css_class(COMPACT_MENU_CLASS)
        assert action_buttons(popover, "set_active_version")
        assert "Missing wrapping menu slot" not in caplog.text

        # Simulate activating Unstage and immediately filtering the row out of ColumnView.
        assert popover.activate_action("win.unstage_mod", GLib.Variant.new_string(item.group_id))
        view.list_store.remove_all()
        popover.popdown()
        wait_until(lambda: not popover.get_visible())
        dispatch_idle_barrier()

        assert unstaged == [item.group_id]
        assert popover.get_parent() is view
        assert popover.get_realized()
        assert popover.get_surface() == surface

        closed_hid = view._status_popover_closed_hid
        assert closed_hid != 0
        view._on_view_destroy()
        assert not popover.handler_is_connected(closed_hid)
        assert popover.get_parent() is None
        assert popover.get_surface() is None
    finally:
        view._on_view_destroy()
        if view.get_parent() is anchor:
            anchor.remove(view)


def test_requirements_section_retains_popover_surface_across_reload(menu_host, monkeypatch):
    from unittest.mock import MagicMock

    from dunamodmanager.gui.mod_details.requirements_section import (
        ModRequirementsSection,
        RequirementCardRow,
    )

    window, anchor, _actions = menu_host
    monkeypatch.setattr(
        "dunamodmanager.gui.mod_details.requirements_section.run_in_background",
        lambda *a, **k: None,
    )
    manager = MagicMock()
    manager.nexus_fetch_queue = None
    item = ModItem(mod_uid="test_mod_req", title="Synthetic Host Mod")
    section = ModRequirementsSection(
        manager=manager,
        get_current_item=lambda: item,
        get_root_window=lambda: window,
    )
    anchor.append(section)
    req_entry = {
        "req_mod_uid": "test_dep_1",
        "req_mod_name": "Synthetic Dependency",
        "status": "disabled",
    }
    section.populate_requirements(([req_entry], []), item, "test_game", True)
    wait_until(lambda: section.get_mapped() and section.get_width() > 0)

    try:
        (card,) = find_widgets(section, RequirementCardRow)
        assert card.btn_more is not None
        wait_until(card.btn_more.get_mapped)
        card.btn_more.emit("clicked")

        popover = section._quick_actions_popover
        assert popover is not None
        assert popover.get_parent() is section
        wait_until(popover.get_mapped)
        surface = popover.get_surface()
        assert surface is not None

        # Replacing all requirement rows must hide the popover without destroying its surface.
        section.populate_requirements(([req_entry], []), item, "test_game", True)
        wait_until(lambda: not popover.get_visible())
        dispatch_idle_barrier()
        assert popover.get_parent() is section
        assert popover.get_realized()
        assert popover.get_surface() == surface

        section.cleanup()
        assert popover.get_parent() is None
        assert popover.get_surface() is None
    finally:
        section.cleanup()
        if section.get_parent() is anchor:
            anchor.remove(section)
