import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from cairo import FORMAT_ARGB32, ImageSurface
from gi.repository import Adw, Gtk, Pango  # type: ignore

from dunamodmanager.core.fomod import (
    FOMODConfig,
    FOMODFileInstall,
    FOMODGroup,
    FOMODPlugin,
    FOMODStep,
)
from dunamodmanager.core.models.recipe import RecipeType, StagingRecipe
from dunamodmanager.gui.fomod_dialog import FOMODInstallerDialog
from tests.async_helpers import find_widgets


@pytest.fixture
def mock_parent_window():
    Adw.init()
    win = Gtk.Window()
    yield win
    for child in list(Gtk.Window.get_toplevels()):
        if child.get_transient_for() is win:
            child.destroy()
    win.destroy()


@pytest.fixture
def sample_fomod_config():
    p1 = FOMODPlugin(
        name="Option Red",
        description="Red livery option",
        image_path="fomod/red.jpg",
        condition_flags={"livery": "red"},
        files=[FOMODFileInstall(source="fomod/red.xl", destination="archive/pc/mod/red.xl")],
    )
    p2 = FOMODPlugin(
        name="Option Blue",
        description="Blue livery option",
        image_path="fomod/blue.jpg",
        condition_flags={"livery": "blue"},
        files=[FOMODFileInstall(source="fomod/blue.xl", destination="archive/pc/mod/blue.xl")],
    )
    g1 = FOMODGroup(name="Liveries", group_type="SelectExactlyOne", plugins=[p1, p2])
    step1 = FOMODStep(name="Livery Selection", groups=[g1])

    p_extra = FOMODPlugin(
        name="Extra Sound",
        description="Engine audio",
        files=[
            FOMODFileInstall(
                source="fomod/engine.bin",
                destination="sound/engine.bin",
            )
        ],
    )
    g2 = FOMODGroup(name="Audio Addons", group_type="SelectAny", plugins=[p_extra])
    step2 = FOMODStep(name="Sound Options", groups=[g2])

    req_file = FOMODFileInstall(
        source="fomod/base.archive",
        destination="archive/pc/mod/base.archive",
    )

    return FOMODConfig(
        module_name="Super Car Mod",
        required_files=[req_file],
        steps=[step1, step2],
    )


def test_fomod_dialog_navigation_and_install(
    mock_parent_window, sample_fomod_config, tmp_path: Path
):
    install_mock = MagicMock()
    cancel_mock = MagicMock()

    staging = tmp_path / "staged_mod"
    staging.mkdir()
    (staging / "fomod").mkdir()

    dialog = FOMODInstallerDialog(
        parent=mock_parent_window,
        fomod_config=sample_fomod_config,
        staging_dir=staging,
        on_install_callback=install_mock,
        on_cancel_callback=cancel_mock,
    )

    # Initially at step 0 (Livery Selection)
    assert dialog.current_step_idx == 0
    assert not dialog.btn_back.get_sensitive()
    assert dialog.btn_next.get_label() == "Next"
    # Blocked because no option is chosen in required field
    assert not dialog.btn_next.get_sensitive()
    assert dialog.btn_next.get_tooltip_text() is not None

    # Select Option Red in Liveries group
    dialog.selections[0]["Liveries"] = [sample_fomod_config.steps[0].groups[0].plugins[0]]
    dialog._recalculate_flags()
    dialog._update_nav_buttons(0)

    assert dialog.btn_next.get_sensitive()
    assert dialog.btn_next.get_tooltip_text() is None

    # Step forward to step 1 (Sound Options - SelectAny is optional)
    dialog.btn_next.emit("clicked")
    assert dialog.current_step_idx == 1
    assert dialog.btn_back.get_sensitive()
    assert dialog.btn_next.get_label() == "Install Mod"
    assert dialog.btn_next.get_sensitive()

    # Step back
    dialog.btn_back.emit("clicked")
    assert dialog.current_step_idx == 0
    assert not dialog.btn_back.get_sensitive()

    # Step forward and finish install
    dialog.btn_next.emit("clicked")
    dialog.btn_next.emit("clicked")

    assert install_mock.called
    installed_files = install_mock.call_args[0][0]
    destinations = [f.destination for f in installed_files]
    assert "archive/pc/mod/base.archive" in destinations
    assert "archive/pc/mod/red.xl" in destinations
    assert not cancel_mock.called


def test_fomod_dialog_multi_step_flag_dependencies(mock_parent_window, tmp_path: Path):
    # Step 0: Intro (sets btuning_parts = On)
    p_tuning = FOMODPlugin(
        name="install tuning parts",
        condition_flags={"btuning_parts": "On"},
    )
    g0 = FOMODGroup(name="intro", group_type="SelectExactlyOne", plugins=[p_tuning])
    step0 = FOMODStep(name="intro", groups=[g0])

    # Step 1: Body (sets bwidebody = Off or On)
    p_wb_off = FOMODPlugin(
        name="widebody off",
        condition_flags={"bwidebody": "Off"},
    )
    p_wb_on = FOMODPlugin(
        name="widebody on",
        condition_flags={"bwidebody": "On"},
    )
    g1 = FOMODGroup(
        name="widebody",
        group_type="SelectExactlyOne",
        plugins=[p_wb_off, p_wb_on],
    )
    vis_step1 = ET.fromstring(
        '<visible><dependencies operator="And">'
        '<flagDependency flag="btuning_parts" value="On"/>'
        "</dependencies></visible>"
    )
    step1 = FOMODStep(name="body", visible_conditions=vis_step1, groups=[g1])

    # Step 2: Bumpers (only visible if btuning_parts == On AND bwidebody == Off)
    p_bumper = FOMODPlugin(name="front bumper 01")
    g2 = FOMODGroup(name="bumpers", group_type="SelectExactlyOne", plugins=[p_bumper])
    vis_step2 = ET.fromstring(
        '<visible><dependencies operator="And">'
        '<flagDependency flag="btuning_parts" value="On"/>'
        '<flagDependency flag="bwidebody" value="Off"/>'
        "</dependencies></visible>"
    )
    step2 = FOMODStep(name="bumpers", visible_conditions=vis_step2, groups=[g2])

    cfg = FOMODConfig(
        module_name="GT86 Test",
        steps=[step0, step1, step2],
    )

    dialog = FOMODInstallerDialog(
        parent=mock_parent_window,
        fomod_config=cfg,
        staging_dir=tmp_path,
        on_install_callback=MagicMock(),
    )

    # Step 0: Select tuning parts
    dialog.selections[0]["intro"] = [p_tuning]
    dialog._recalculate_flags()
    assert dialog.flags.get("btuning_parts") == "On"

    # Step 1 should be visible
    visible_steps = dialog._get_visible_step_indices()
    assert 1 in visible_steps

    # When widebody off is selected in Step 1:
    dialog.selections[1] = {"widebody": [p_wb_off]}
    dialog._recalculate_flags()
    assert dialog.flags.get("bwidebody") == "Off"

    # Step 2 MUST be visible!
    visible_steps = dialog._get_visible_step_indices()
    assert 2 in visible_steps

    # When widebody on is selected instead:
    dialog.selections[1] = {"widebody": [p_wb_on]}
    dialog._recalculate_flags()
    assert dialog.flags.get("bwidebody") == "On"

    # Step 2 MUST NOT be visible!
    visible_steps = dialog._get_visible_step_indices()
    assert 2 not in visible_steps


def test_fomod_dialog_double_click_image(mock_parent_window, sample_fomod_config, tmp_path: Path):
    staging = tmp_path / "img_test"
    staging.mkdir()
    (staging / "fomod").mkdir()
    img_file = staging / "fomod" / "red.jpg"
    ImageSurface(FORMAT_ARGB32, 1, 1).write_to_png(str(img_file))

    dialog = FOMODInstallerDialog(
        parent=mock_parent_window,
        fomod_config=sample_fomod_config,
        staging_dir=staging,
        on_install_callback=MagicMock(),
    )

    plugin = sample_fomod_config.steps[0].groups[0].plugins[0]
    with patch(
        "dunamodmanager.gui.fomod_dialog.run_in_background",
        side_effect=lambda worker, success: success(worker()),
    ):
        dialog._update_preview(plugin)
    assert dialog.current_preview_image_path == img_file

    with patch("subprocess.Popen") as mock_popen:
        # Simulate double click
        dialog._on_image_double_click(MagicMock(), 2, 0.0, 0.0)
        mock_popen.assert_called_once_with(["xdg-open", str(img_file)])


def test_fomod_dialog_cancel(mock_parent_window, sample_fomod_config, tmp_path: Path):
    install_mock = MagicMock()
    cancel_mock = MagicMock()

    dialog = FOMODInstallerDialog(
        parent=mock_parent_window,
        fomod_config=sample_fomod_config,
        staging_dir=tmp_path,
        on_install_callback=install_mock,
        on_cancel_callback=cancel_mock,
    )

    dialog._on_cancel()
    assert cancel_mock.called
    assert not install_mock.called


def test_fomod_dialog_prepopulates_from_saved_recipe(
    mock_parent_window, sample_fomod_config, tmp_path: Path
):
    saved_recipe = StagingRecipe(
        game_id="test_game",
        mod_uid="2f0abcc2-fde1-5c63-9702-ba12f8faa684",
        recipe_type=RecipeType.FOMOD,
        fomod_selections={"Livery Selection": ["Option Blue"]},
        fomod_flags={"livery": "blue"},
    )

    callback = MagicMock()

    dialog = FOMODInstallerDialog(
        parent=mock_parent_window,
        fomod_config=sample_fomod_config,
        staging_dir=tmp_path,
        on_install_callback=callback,
        saved_recipe=saved_recipe,
    )

    try:
        # Check that Option Blue was pre-selected in self.selections
        assert 0 in dialog.selections
        assert "Liveries" in dialog.selections[0]
        selected_plugins = dialog.selections[0]["Liveries"]
        assert len(selected_plugins) == 1
        assert selected_plugins[0].name == "Option Blue"
        assert dialog.flags.get("livery") == "blue"

        # Simulate finishing installation
        dialog._finish_installation()

        # Callback should receive (all_installs, fomod_selections, flags)
        callback.assert_called_once()
        args = callback.call_args[0]
        installs, fomod_selections, flags = args
        assert len(installs) == 2
        assert any(i.destination == "archive/pc/mod/blue.xl" for i in installs)
        assert any(i.destination == "archive/pc/mod/base.archive" for i in installs)
        assert fomod_selections == {"Livery Selection": ["Option Blue"]}
        assert flags.get("livery") == "blue"
    finally:
        dialog.destroy()


def test_fomod_select_at_most_one_allows_toggle_off_and_mutual_exclusion(
    mock_parent_window, tmp_path: Path
):
    """SelectAtMostOne allows switching between options and deselecting back to zero."""
    p_alpha = FOMODPlugin(
        name="Alpha Option",
        description="Alpha description",
        condition_flags={"choice": "alpha"},
        files=[FOMODFileInstall(source="a.bin", destination="mods/a.bin")],
    )
    p_beta = FOMODPlugin(
        name="Beta Option",
        description="Beta description",
        condition_flags={"choice": "beta"},
        files=[FOMODFileInstall(source="b.bin", destination="mods/b.bin")],
    )
    group = FOMODGroup(
        name="Optional Variant",
        group_type="SelectAtMostOne",
        plugins=[p_alpha, p_beta],
    )
    cfg = FOMODConfig(
        module_name="Modular Test Pack",
        steps=[FOMODStep(name="Optional Step", groups=[group])],
    )

    install_mock = MagicMock()
    dialog = FOMODInstallerDialog(
        parent=mock_parent_window,
        fomod_config=cfg,
        staging_dir=tmp_path,
        on_install_callback=install_mock,
    )
    try:
        checks = find_widgets(dialog.groups_container, Gtk.CheckButton)
        assert len(checks) == 2
        chk_alpha, chk_beta = checks

        assert dialog.selections[0]["Optional Variant"] == []
        assert dialog.btn_next.get_sensitive() is True

        # Select first option
        chk_alpha.emit("activate")
        assert chk_alpha.get_active() is True
        assert chk_beta.get_active() is False
        assert dialog.selections[0]["Optional Variant"] == [p_alpha]
        assert dialog.flags.get("choice") == "alpha"

        # Switch to second option (mutual exclusion)
        chk_beta.emit("activate")
        assert chk_alpha.get_active() is False
        assert chk_beta.get_active() is True
        assert dialog.selections[0]["Optional Variant"] == [p_beta]
        assert dialog.flags.get("choice") == "beta"

        # Deselect active option back to zero selections
        chk_beta.emit("activate")
        assert chk_alpha.get_active() is False
        assert chk_beta.get_active() is False
        assert dialog.selections[0]["Optional Variant"] == []
        assert "choice" not in dialog.flags
        assert dialog.btn_next.get_sensitive() is True

        dialog._finish_installation()
        install_mock.assert_called_once()
        assert install_mock.call_args[0][0] == []
    finally:
        dialog.destroy()


def test_fomod_markup_safety_focus_preview_and_shrinkable_panes(mock_parent_window, tmp_path: Path):
    """FOMOD dialog keeps plain window titles unescaped, parses Pango markup safely,
    updates preview on keyboard focus for locked/required options, and allows shrinking panes."""
    p_req = FOMODPlugin(
        name="Core & <Base>",
        description="Required core package description",
        type_name="Required",
    )
    p_opt = FOMODPlugin(
        name="Addon & <Extra>",
        description="Optional addon description",
        type_name="Recommended & <Safe>",
    )
    g_req = FOMODGroup(name="Core & <Group>", group_type="SelectExactlyOne", plugins=[p_req])
    g_opt = FOMODGroup(name="Extras & <More>", group_type="SelectAtMostOne", plugins=[p_opt])
    cfg = FOMODConfig(
        module_name="Mod & <Pack> 'v1'",
        steps=[FOMODStep(name="Step & <1>", groups=[g_req, g_opt])],
    )

    dialog = FOMODInstallerDialog(
        parent=mock_parent_window,
        fomod_config=cfg,
        staging_dir=tmp_path,
        on_install_callback=MagicMock(),
    )
    try:
        # Adw.WindowTitle is plain text and must not leak XML entities
        assert dialog.window_title.get_title() == "Mod & <Pack> 'v1'"
        assert "Step & <1>" in (dialog.window_title.get_subtitle() or "")
        assert "&amp;" not in (dialog.window_title.get_subtitle() or "")

        # Panes must allow shrinking for compact viewports
        assert dialog.paned.get_shrink_start_child() is True
        assert dialog.paned.get_shrink_end_child() is True

        from tests.async_helpers import widget_markup_label

        # Group titles/descriptions and row titles/subtitles must parse cleanly as Pango markup
        for pref_group in dialog.group_pref_widgets.values():
            Pango.parse_markup(widget_markup_label(pref_group, "title"), -1, "\0")
            desc = widget_markup_label(pref_group, "description")
            if desc:
                Pango.parse_markup(desc, -1, "\0")

        rows = find_widgets(dialog.groups_container, Adw.ActionRow)
        assert len(rows) == 2
        for row in rows:
            Pango.parse_markup(widget_markup_label(row, "title"), -1, "\0")
            sub = widget_markup_label(row, "subtitle")
            if sub:
                Pango.parse_markup(sub, -1, "\0")

        # Toggling option updates group description safely (escaping any special chars)
        checks = find_widgets(dialog.groups_container, Gtk.CheckButton)
        checks[1].emit("activate")
        opt_group = dialog.group_pref_widgets["Extras & <More>"]
        if opt_group.get_description():
            Pango.parse_markup(widget_markup_label(opt_group, "description"), -1, "\0")

        # Focus controller on the required/locked option row updates preview
        req_row, opt_row = rows
        assert not checks[0].get_sensitive()

        def _emit_focus_enter(widget: Gtk.Widget) -> None:
            controllers = widget.observe_controllers()
            for idx in range(controllers.get_n_items()):
                ctrl = controllers.get_item(idx)
                if isinstance(ctrl, Gtk.EventControllerFocus):
                    ctrl.emit("enter")

        _emit_focus_enter(opt_row)
        assert dialog.desc_label.get_text() == "Optional addon description"

        _emit_focus_enter(req_row)
        assert dialog.desc_label.get_text() == "Required core package description"
    finally:
        dialog.destroy()


def test_fomod_preview_placeholder_and_image_keep_consistent_size(
    mock_parent_window, sample_fomod_config, tmp_path: Path
):
    staging = tmp_path / "preview_size_test"
    staging.mkdir()
    (staging / "fomod").mkdir()
    # Oversized portrait image that previously expanded Gtk.Picture beyond the placeholder
    tall_img = staging / "fomod" / "red.jpg"
    ImageSurface(FORMAT_ARGB32, 600, 1200).write_to_png(str(tall_img))

    dialog = FOMODInstallerDialog(
        parent=mock_parent_window,
        fomod_config=sample_fomod_config,
        staging_dir=staging,
        on_install_callback=MagicMock(),
    )

    try:
        # Placeholder state
        dialog._update_preview(None)
        assert dialog._preview_artwork.stack.get_visible_child_name() == "placeholder"
        ph_min, ph_nat, _, _ = dialog.img_frame.measure(Gtk.Orientation.VERTICAL, 480)

        # Loaded oversized portrait image state
        plugin_with_img = sample_fomod_config.steps[0].groups[0].plugins[0]
        with patch(
            "dunamodmanager.gui.fomod_dialog.run_in_background",
            side_effect=lambda worker, success: success(worker()),
        ):
            dialog._update_preview(plugin_with_img)

        assert dialog._preview_artwork.stack.get_visible_child_name() == "picture"
        paintable = dialog.picture.get_paintable()
        assert paintable is not None
        assert (paintable.get_intrinsic_width(), paintable.get_intrinsic_height()) == (960, 540)

        img_min, img_nat, _, _ = dialog.img_frame.measure(Gtk.Orientation.VERTICAL, 480)
        assert (img_min, img_nat) == (ph_min, ph_nat)

        # Missing image falls back cleanly to placeholder with identical frame size
        plugin_no_img = sample_fomod_config.steps[1].groups[0].plugins[0]
        dialog._update_preview(plugin_no_img)
        assert dialog._preview_artwork.stack.get_visible_child_name() == "placeholder"
        reset_min, reset_nat, _, _ = dialog.img_frame.measure(Gtk.Orientation.VERTICAL, 480)
        assert (reset_min, reset_nat) == (ph_min, ph_nat)
    finally:
        dialog.destroy()


def test_fomod_clicking_already_selected_option_skips_preview_rerender(
    mock_parent_window, sample_fomod_config, tmp_path: Path
):
    staging = tmp_path / "preview_rerender_test"
    staging.mkdir()
    (staging / "fomod").mkdir()
    img_path = staging / "fomod" / "blue.jpg"
    ImageSurface(FORMAT_ARGB32, 320, 180).write_to_png(str(img_path))

    dialog = FOMODInstallerDialog(
        parent=mock_parent_window,
        fomod_config=sample_fomod_config,
        staging_dir=staging,
        on_install_callback=MagicMock(),
    )

    try:
        plugin_blue = sample_fomod_config.steps[0].groups[0].plugins[1]
        blue_btn = dialog._group_checkbuttons["Liveries"][1]
        assert blue_btn.get_active() is False

        with patch(
            "dunamodmanager.gui.fomod_dialog.run_in_background",
            side_effect=lambda worker, success: success(worker()),
        ) as bg_mock:
            blue_btn.set_active(True)
            assert bg_mock.call_count == 1
            assert dialog._preview_artwork.stack.get_visible_child_name() == "picture"
            initial_paintable = dialog.picture.get_paintable()
            assert initial_paintable is not None
            initial_path = dialog.current_preview_image_path
            assert initial_path is not None

            # Simulate clicking/focusing the already-selected single-choice option again
            dialog._update_preview(plugin_blue)
            assert bg_mock.call_count == 1
            assert dialog._preview_artwork.stack.get_visible_child_name() == "picture"
            assert dialog.picture.get_paintable() is initial_paintable
            assert dialog.current_preview_image_path == initial_path
    finally:
        dialog.destroy()


def test_fomod_show_preview_late_callback_after_destroy_does_not_crash(
    mock_parent_window, sample_fomod_config, tmp_path: Path, queued_background
):
    """Late preview image callbacks completing after destroy or cancel do not crash."""
    staging = tmp_path / "late_preview_test"
    staging.mkdir()
    (staging / "fomod").mkdir()
    img_path = staging / "fomod" / "red.jpg"
    ImageSurface(FORMAT_ARGB32, 160, 90).write_to_png(str(img_path))

    queue = queued_background("dunamodmanager.gui.fomod_dialog.run_in_background")
    dialog = FOMODInstallerDialog(
        parent=mock_parent_window,
        fomod_config=sample_fomod_config,
        staging_dir=staging,
        on_install_callback=MagicMock(),
    )
    try:
        # __init__ renders step 0 and queues the preview for its first option
        assert len(queue) == 1

        dialog.destroy()
        queue.drain()
    finally:
        dialog.destroy()

    # Verify cancel path also ignores late preview callbacks cleanly
    canceled_dialog = FOMODInstallerDialog(
        parent=mock_parent_window,
        fomod_config=sample_fomod_config,
        staging_dir=staging,
        on_install_callback=MagicMock(),
    )
    try:
        assert len(queue) == 1

        canceled_dialog._on_cancel()
        queue.drain()
        assert canceled_dialog.current_preview_image_path is None
    finally:
        canceled_dialog.destroy()


def test_fomod_show_preview_corrupt_image_falls_back_gracefully(
    mock_parent_window, sample_fomod_config, tmp_path: Path, sync_background
):
    """Corrupt or unreadable preview images fall back to the placeholder without crashing."""
    staging = tmp_path / "corrupt_preview_test"
    staging.mkdir()
    (staging / "fomod").mkdir()
    corrupt_img = staging / "fomod" / "red.jpg"
    corrupt_img.write_bytes(b"not a valid image payload")

    sync_background("dunamodmanager.gui.fomod_dialog.run_in_background")
    dialog = FOMODInstallerDialog(
        parent=mock_parent_window,
        fomod_config=sample_fomod_config,
        staging_dir=staging,
        on_install_callback=MagicMock(),
    )
    try:
        plugin_red = sample_fomod_config.steps[0].groups[0].plugins[0]
        dialog._update_preview(plugin_red)
        assert dialog.current_preview_image_path is None
        assert dialog._preview_artwork.stack.get_visible_child_name() == "placeholder"
        assert dialog.img_frame.get_tooltip_text() is None
    finally:
        dialog.destroy()


pytestmark = pytest.mark.usefixtures("test_plugin")
