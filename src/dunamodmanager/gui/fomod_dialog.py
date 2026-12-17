"""Interactive FOMOD installer dialog for selecting mod options and presets."""

import logging
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING

import gi

from dunamodmanager.gui.utils.desktop import open_path

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk

from dunamodmanager.core.fomod import (
    FOMODConfig,
    FOMODFileState,
    FOMODGroup,
    FOMODPlugin,
    evaluate_dependencies,
    is_step_visible,
    resolve_case_insensitive_path,
)
from dunamodmanager.core.i18n import translate, translate_markup
from dunamodmanager.core.image_normalizer import normalize_image_from_file
from dunamodmanager.core.models.recipe import StagingRecipe
from dunamodmanager.gui.components.artwork import Artwork
from dunamodmanager.gui.components.rounded_image import RoundedAspectFrame, RoundedPicture
from dunamodmanager.gui.constants import CARD_CORNER_RADIUS
from dunamodmanager.gui.utils.async_helpers import run_in_background
from dunamodmanager.gui.utils.image_helpers import pixbuf_to_texture
from dunamodmanager.gui.utils.keybindings import bind_escape_to_close
from dunamodmanager.gui.utils.markup import safe_markup_escape
from dunamodmanager.gui.utils.text_overflow import configure_action_row_overflow

if TYPE_CHECKING:
    from gi.repository import GdkPixbuf

logger = logging.getLogger(__name__)


class FOMODInstallerDialog(Adw.Window):
    """
    Step-by-step interactive FOMOD installer window presenting mod options,
    descriptions, preview images, and dependency flag tracking.
    """

    def __init__(
        self,
        parent: Gtk.Window,
        fomod_config: FOMODConfig,
        staging_dir: Path,
        on_install_callback: Callable[..., None],
        on_cancel_callback: Callable[[], None] | None = None,
        saved_recipe: StagingRecipe | None = None,
        *,
        file_states: Mapping[str, FOMODFileState] | None = None,
    ) -> None:
        super().__init__(transient_for=parent, modal=True)
        self.fomod_config = fomod_config
        self.staging_dir = staging_dir
        self.on_install_callback = on_install_callback
        self.on_cancel_callback = on_cancel_callback
        self.file_states = file_states if file_states is not None else {}
        self._finished = False
        self._preview_request = 0
        self._current_preview_plugin: FOMODPlugin | None = None

        self.set_title(translate("ui.fomod.title", mod_name=fomod_config.module_name))
        self.set_default_size(960, 640)
        self.set_size_request(640, 480)
        bind_escape_to_close(self, on_close=self._on_cancel)
        self.connect("close-request", self._on_close_request)

        self.flags: dict[str, str] = {}
        self.current_step_idx = 0
        self.group_pref_widgets: dict[str, Adw.PreferencesGroup] = {}
        self._group_checkbuttons: dict[str, list[Gtk.CheckButton]] = {}
        self._syncing_radio_group = False
        self.current_preview_image_path: Path | None = None

        self._build_ui()
        saved_selections = (saved_recipe.fomod_selections or {}) if saved_recipe else {}
        self.selections: dict[int, dict[str, list[FOMODPlugin]]] = {
            idx: {
                group.name: group.initial_selection(
                    saved_selections.get(step.name, []), default_select_all=True
                )
                for group in step.groups
            }
            for idx, step in enumerate(fomod_config.steps)
        }
        visible = self._get_visible_step_indices()
        if visible:
            self.current_step_idx = visible[0]
            self._render_step(self.current_step_idx)

    def present(self) -> None:
        if self._finished:
            return
        if self._get_visible_step_indices():
            super().present()
        else:
            self._finish_installation()

    def _build_ui(self) -> None:
        toolbar_view = Adw.ToolbarView()
        self.set_content(toolbar_view)

        # Header Bar
        self.header_bar = Adw.HeaderBar()
        self.header_bar.set_show_end_title_buttons(True)
        self.window_title = Adw.WindowTitle()
        self.window_title.set_title(self.fomod_config.module_name)
        self.header_bar.set_title_widget(self.window_title)
        toolbar_view.add_top_bar(self.header_bar)

        # Main 45-55 proportional Paned layout
        self.paned = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL)
        self.paned.set_margin_top(16)
        self.paned.set_margin_bottom(16)
        self.paned.set_margin_start(16)
        self.paned.set_margin_end(16)
        self.paned.set_position(380)
        self.paned.set_shrink_start_child(True)
        self.paned.set_shrink_end_child(True)
        self.paned.set_resize_start_child(True)
        self.paned.set_resize_end_child(True)
        toolbar_view.set_content(self.paned)

        # Left Column: Options list (Scrolled, ~45% width)
        left_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        left_box.set_hexpand(True)
        left_box.set_vexpand(True)
        left_box.set_margin_end(8)

        self.groups_scroller = Gtk.ScrolledWindow()
        self.groups_scroller.set_vexpand(True)
        self.groups_scroller.set_policy(Gtk.PolicyType.EXTERNAL, Gtk.PolicyType.AUTOMATIC)
        self.groups_container = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
        self.groups_scroller.set_child(self.groups_container)
        left_box.append(self.groups_scroller)
        self.paned.set_start_child(left_box)

        # Right Column: Preview & Description Pane (~55% width)
        right_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        right_box.set_hexpand(True)
        right_box.set_vexpand(True)
        right_box.set_margin_start(8)

        # Preview Image Frame with double click to open via xdg-open
        self.img_frame = RoundedAspectFrame(
            xalign=0.5,
            yalign=0.5,
            ratio=16.0 / 9.0,
            obey_child=False,
            radius=CARD_CORNER_RADIUS,
        )
        self.img_frame.set_hexpand(True)
        self.img_frame.set_vexpand(False)
        self.img_frame.set_valign(Gtk.Align.START)
        self.img_frame.set_halign(Gtk.Align.FILL)
        self.img_frame.set_size_request(-1, 240)
        self.img_frame.set_overflow(Gtk.Overflow.HIDDEN)
        self.img_frame.add_css_class("card")

        placeholder_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        placeholder_box.set_hexpand(True)
        placeholder_box.set_vexpand(True)
        placeholder_box.set_halign(Gtk.Align.FILL)
        placeholder_box.set_valign(Gtk.Align.FILL)

        self.no_img_label = Gtk.Label(label=translate("ui.fomod.no_preview_image"))
        self.no_img_label.add_css_class("dim-label")
        self.no_img_label.set_valign(Gtk.Align.CENTER)
        self.no_img_label.set_halign(Gtk.Align.CENTER)
        self.no_img_label.set_hexpand(True)
        self.no_img_label.set_vexpand(True)
        placeholder_box.append(self.no_img_label)

        self.picture = RoundedPicture(radius=CARD_CORNER_RADIUS)
        self.picture.set_can_shrink(True)
        self.picture.set_content_fit(Gtk.ContentFit.CONTAIN)
        self.picture.set_hexpand(True)
        self.picture.set_vexpand(True)
        self.picture.set_halign(Gtk.Align.FILL)
        self.picture.set_valign(Gtk.Align.FILL)

        self._preview_artwork = Artwork(self.picture, placeholder_box)
        self.img_frame.set_child(self._preview_artwork.stack)

        # Double click controller on preview frame
        img_click_gesture = Gtk.GestureClick.new()
        img_click_gesture.set_button(1)
        img_click_gesture.connect("pressed", self._on_image_double_click)
        self.img_frame.add_controller(img_click_gesture)

        right_box.append(self.img_frame)

        # Description Header & Scrolled Label
        desc_label_title = Gtk.Label(label=translate_markup("ui.fomod.option_details_title"))
        desc_label_title.set_use_markup(True)
        desc_label_title.set_halign(Gtk.Align.START)
        right_box.append(desc_label_title)

        self.desc_scroller = Gtk.ScrolledWindow()
        self.desc_scroller.set_vexpand(True)
        self.desc_scroller.set_min_content_height(180)
        self.desc_scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.desc_label = Gtk.Label(label=translate("ui.fomod.hover_preview"))
        self.desc_label.set_wrap(True)
        self.desc_label.set_xalign(0.0)
        self.desc_label.set_yalign(0.0)
        self.desc_label.set_selectable(True)
        self.desc_scroller.set_child(self.desc_label)
        right_box.append(self.desc_scroller)

        self.paned.set_end_child(right_box)

        # Bottom Action Bar
        bottom_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        bottom_bar.set_margin_top(8)
        bottom_bar.set_margin_bottom(12)
        bottom_bar.set_margin_start(16)
        bottom_bar.set_margin_end(16)

        self.btn_cancel = Gtk.Button(label=translate("ui.common.cancel"))
        self.btn_cancel.connect("clicked", lambda _: self._on_cancel())
        bottom_bar.append(self.btn_cancel)

        # Right-aligned nav buttons
        nav_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        nav_box.set_hexpand(True)
        nav_box.set_halign(Gtk.Align.END)

        self.btn_back = Gtk.Button(label=translate("ui.fomod.back_btn"))
        self.btn_back.connect("clicked", lambda _: self._on_back())
        nav_box.append(self.btn_back)

        self.btn_next = Gtk.Button(label=translate("ui.fomod.next_btn"))
        self.btn_next.add_css_class("suggested-action")
        self.btn_next.connect("clicked", lambda _: self._on_next())
        nav_box.append(self.btn_next)

        bottom_bar.append(nav_box)
        toolbar_view.add_bottom_bar(bottom_bar)

    def _on_image_double_click(
        self, _gesture: Gtk.GestureClick, n_press: int, _x: float, _y: float
    ) -> None:
        """Opens full image in default desktop viewer on double click."""
        if n_press == 2 and self.current_preview_image_path:
            open_path(self.current_preview_image_path)

    def _get_visible_step_indices(self) -> list[int]:
        """Calculates visible step indices sequentially propagating flags."""
        temp_flags: dict[str, str] = {}
        visible: list[int] = []
        for idx, step in enumerate(self.fomod_config.steps):
            if is_step_visible(step, temp_flags, self.file_states):
                visible.append(idx)
                if idx in self.selections:
                    for plugins in self.selections[idx].values():
                        for p in plugins:
                            temp_flags.update(p.condition_flags)
        return visible

    def _recalculate_flags(self) -> None:
        self.flags.clear()
        for idx, step in enumerate(self.fomod_config.steps):
            if is_step_visible(step, self.flags, self.file_states):
                if idx in self.selections:
                    for plugins in self.selections[idx].values():
                        for p in plugins:
                            self.flags.update(p.condition_flags)

    def _scroll_to_top(self) -> bool:
        if self._finished:
            return GLib.SOURCE_REMOVE
        v_adj = self.groups_scroller.get_vadjustment()
        if v_adj:
            v_adj.set_value(0.0)
        h_adj = self.groups_scroller.get_hadjustment()
        if h_adj:
            h_adj.set_value(0.0)

        desc_v_adj = self.desc_scroller.get_vadjustment()
        if desc_v_adj:
            desc_v_adj.set_value(0.0)
        return GLib.SOURCE_REMOVE

    def _render_step(self, step_idx: int) -> None:
        self._recalculate_flags()
        step = self.fomod_config.steps[step_idx]
        visible_indices = self._get_visible_step_indices()
        pos = visible_indices.index(step_idx) + 1 if step_idx in visible_indices else 1
        total = len(visible_indices)

        self.window_title.set_subtitle(
            translate(
                "ui.fomod.step_title",
                step_num=pos,
                total_steps=total,
                step_name=step.name,
            )
        )

        # Clear existing group widgets
        child = self.groups_container.get_first_child()
        while child:
            next_child = child.get_next_sibling()
            self.groups_container.remove(child)
            child = next_child

        self.group_pref_widgets.clear()
        self._group_checkbuttons.clear()

        # Reset preview to default
        self._update_preview(None)

        first_rendered_plugin: FOMODPlugin | None = None

        for group in step.groups:
            pref_group = Adw.PreferencesGroup()
            pref_group.set_title(safe_markup_escape(group.name))
            self.group_pref_widgets[group.name] = pref_group
            group_buttons: list[Gtk.CheckButton] = []
            self._group_checkbuttons[group.name] = group_buttons

            current_group_sel = self.selections[step_idx].get(group.name, [])

            is_fulfilled = self._is_group_fulfilled(group.group_type, len(current_group_sel))
            hint = self._get_group_hint(group.group_type, is_fulfilled)
            if hint:
                pref_group.set_description(safe_markup_escape(hint))

            first_radio_btn: Gtk.CheckButton | None = None
            locked_group = group.is_single_choice and any(
                plugin.type_name.lower() == "required" for plugin in current_group_sel
            )

            for plugin in group.plugins:
                if first_rendered_plugin is None:
                    first_rendered_plugin = plugin

                row = Adw.ActionRow()
                subtitle = (
                    plugin.type_name
                    if plugin.type_name and plugin.type_name.lower() != "optional"
                    else None
                )
                configure_action_row_overflow(
                    row,
                    title=plugin.name,
                    subtitle=subtitle,
                    title_lines=2,
                    subtitle_lines=1,
                )

                chk = Gtk.CheckButton()
                chk.set_valign(Gtk.Align.CENTER)
                group_buttons.append(chk)

                # Only SelectExactlyOne uses GTK radio grouping; SelectAtMostOne can uncheck to 0.
                if group.group_type == "SelectExactlyOne" and not locked_group:
                    if first_radio_btn is None:
                        first_radio_btn = chk
                    else:
                        chk.set_group(first_radio_btn)

                is_active = plugin in current_group_sel
                chk.set_active(is_active)

                if locked_group or plugin.type_name.lower() == "required":
                    chk.set_sensitive(False)

                chk.connect(
                    "toggled",
                    self._on_option_toggled,
                    step_idx,
                    group,
                    plugin,
                )

                row.add_prefix(chk)
                row.set_activatable_widget(chk)

                # Update preview on row click or keyboard focus (including required/locked rows)
                click_gesture = Gtk.GestureClick.new()
                click_gesture.connect(
                    "pressed",
                    lambda _g, _n, _x, _y, p=plugin: self._update_preview(p),
                )
                row.add_controller(click_gesture)

                focus_ctrl = Gtk.EventControllerFocus.new()
                focus_ctrl.connect(
                    "enter",
                    lambda _c, p=plugin: self._update_preview(p),
                )
                row.add_controller(focus_ctrl)

                pref_group.add(row)

            self.groups_container.append(pref_group)

        self._recalculate_flags()
        self._update_nav_buttons(step_idx)

        # Show preview for the currently selected or first plugin
        selected_plugins: list[FOMODPlugin] = []
        for g_sel in self.selections[step_idx].values():
            selected_plugins.extend(g_sel)
        if selected_plugins:
            self._update_preview(selected_plugins[0])
        elif first_rendered_plugin:
            self._update_preview(first_rendered_plugin)

        # Ensure scroll position resets to the top reliably
        self._scroll_to_top()
        GLib.idle_add(self._scroll_to_top)

    def _is_group_fulfilled(self, group_type: str, sel_count: int) -> bool:
        if group_type == "SelectExactlyOne":
            return sel_count == 1
        if group_type == "SelectAtLeastOne":
            return sel_count >= 1
        if group_type == "SelectAtMostOne":
            return sel_count <= 1
        return True

    def _get_group_hint(self, group_type: str, is_fulfilled: bool) -> str:
        if group_type == "SelectExactlyOne":
            if not is_fulfilled:
                return translate("ui.fomod.hints.select_exactly_one_unfulfilled")
            return translate("ui.fomod.hints.select_exactly_one_fulfilled")
        if group_type == "SelectAtLeastOne":
            if not is_fulfilled:
                return translate("ui.fomod.hints.select_at_least_one_unfulfilled")
            return translate("ui.fomod.hints.select_at_least_one_fulfilled")
        if group_type == "SelectAtMostOne":
            return translate("ui.fomod.hints.select_at_most_one")
        if group_type == "SelectAny":
            return translate("ui.fomod.hints.select_any")
        if group_type == "SelectAll":
            return translate("ui.fomod.hints.select_all")
        return ""

    def _on_option_toggled(
        self,
        chk: Gtk.CheckButton,
        step_idx: int,
        group: FOMODGroup,
        plugin: FOMODPlugin,
    ) -> None:
        if self._syncing_radio_group:
            return
        if group.is_single_choice:
            if chk.get_active():
                self.selections[step_idx][group.name] = [plugin]
                if group.group_type == "SelectAtMostOne":
                    self._syncing_radio_group = True
                    try:
                        for sibling in self._group_checkbuttons.get(group.name, ()):
                            if sibling is not chk and sibling.get_active():
                                sibling.set_active(False)
                    finally:
                        self._syncing_radio_group = False
                self._update_preview(plugin)
            else:
                curr = self.selections[step_idx].get(group.name, [])
                if plugin in curr:
                    curr.remove(plugin)
        else:
            curr = self.selections[step_idx].setdefault(group.name, [])
            if chk.get_active() and plugin not in curr:
                curr.append(plugin)
                self._update_preview(plugin)
            elif not chk.get_active() and plugin in curr:
                curr.remove(plugin)

        # Update description on the group widget
        pref_group = self.group_pref_widgets.get(group.name)
        if pref_group:
            sel_count = len(self.selections[step_idx].get(group.name, []))
            is_fulfilled = self._is_group_fulfilled(group.group_type, sel_count)
            hint = self._get_group_hint(group.group_type, is_fulfilled)
            pref_group.set_description(safe_markup_escape(hint) if hint else "")

        self._recalculate_flags()
        self._update_nav_buttons(step_idx)

    def _update_preview(self, plugin: FOMODPlugin | None) -> None:
        if plugin is not None and plugin is self._current_preview_plugin:
            return
        self._current_preview_plugin = None
        self._preview_request += 1
        request = self._preview_request
        self.current_preview_image_path = None
        self.img_frame.set_tooltip_text(None)
        if not plugin:
            self._preview_artwork.reset()
            self.desc_label.set_text(translate("ui.fomod.hover_preview"))
            return

        desc_text = (
            plugin.description
            if plugin.description
            else translate("ui.fomod.no_description", name=plugin.name)
        )
        self.desc_label.set_text(desc_text)

        desc_v_adj = self.desc_scroller.get_vadjustment()
        if desc_v_adj:
            desc_v_adj.set_value(0.0)

        image_path = plugin.image_path
        if not image_path:
            self._current_preview_plugin = plugin
            self._preview_artwork.reset()
            return
        artwork_request = self._preview_artwork.begin(image_path)
        staging_dir = self.staging_dir

        def load_preview() -> tuple[Path, GdkPixbuf.Pixbuf] | None:
            try:
                root = staging_dir.resolve()
                path = resolve_case_insensitive_path(root, image_path, directory_boundary=root)
                if path and path.resolve().is_relative_to(root) and path.is_file():
                    pixbuf = normalize_image_from_file(path, target_w=960, target_h=540)
                    if pixbuf is not None:
                        return path, pixbuf
            except (OSError, RuntimeError, ValueError, GLib.Error) as error:
                logger.debug("Could not load FOMOD preview %s: %s", image_path, error)
            return None

        def show_preview(result: tuple[Path, GdkPixbuf.Pixbuf] | None) -> None:
            if self._finished or request != self._preview_request:
                return
            self._current_preview_plugin = plugin
            if result is None:
                self._preview_artwork.complete(artwork_request, None)
                return
            path, pixbuf = result
            texture = pixbuf_to_texture(pixbuf)
            if texture is None:
                self._preview_artwork.complete(artwork_request, None)
                return
            self.current_preview_image_path = path
            self._preview_artwork.complete(artwork_request, texture)
            self.img_frame.set_tooltip_text(translate("ui.fomod.double_click_image_tooltip"))

        run_in_background(load_preview, show_preview)

    def _update_nav_buttons(self, step_idx: int) -> None:
        visible = self._get_visible_step_indices()
        is_first = visible and step_idx == visible[0]
        is_last = visible and step_idx == visible[-1]

        self.btn_back.set_sensitive(not is_first)
        install_lbl = translate("ui.fomod.install_btn")
        next_lbl = translate("ui.fomod.next_btn")
        self.btn_next.set_label(install_lbl if is_last else next_lbl)

        # Validate step requirements
        step = self.fomod_config.steps[step_idx]
        is_valid = True
        step_sel = self.selections.get(step_idx, {})
        missing_groups: list[str] = []

        for group in step.groups:
            sel_count = len(step_sel.get(group.name, []))
            if not self._is_group_fulfilled(group.group_type, sel_count):
                is_valid = False
                missing_groups.append(group.name)

        self.btn_next.set_sensitive(is_valid)
        if not is_valid:
            names = ", ".join(f"'{g}'" for g in missing_groups)
            self.btn_next.set_tooltip_text(
                translate("ui.fomod.tooltip_selection_required", groups=names)
            )
        else:
            self.btn_next.set_tooltip_text(None)

    def _on_back(self) -> None:
        visible = self._get_visible_step_indices()
        if self.current_step_idx in visible:
            idx_in_vis = visible.index(self.current_step_idx)
            if idx_in_vis > 0:
                self.current_step_idx = visible[idx_in_vis - 1]
                self._render_step(self.current_step_idx)

    def _on_next(self) -> None:
        if self._finished or not self.btn_next.get_sensitive():
            return
        visible = self._get_visible_step_indices()
        if not visible:
            self._finish_installation()
            return

        if self.current_step_idx in visible:
            idx_in_vis = visible.index(self.current_step_idx)
            if idx_in_vis < len(visible) - 1:
                self.current_step_idx = visible[idx_in_vis + 1]
                self._render_step(self.current_step_idx)
            else:
                self._finish_installation()
        else:
            self._finish_installation()

    def _finish_installation(self) -> None:
        if self._finished:
            return
        self._finished = True
        self._recalculate_flags()
        all_installs = list(self.fomod_config.required_files)

        visible = self._get_visible_step_indices()
        fomod_selections: dict[str, list[str]] = {}
        for s_idx in visible:
            step = self.fomod_config.steps[s_idx]
            step_plugins: list[str] = []
            for plugins in self.selections[s_idx].values():
                for p in plugins:
                    all_installs.extend(p.files)
                    step_plugins.append(p.name)
            if step_plugins:
                fomod_selections[step.name] = step_plugins

        # Check conditional file installs
        for cond in self.fomod_config.conditional_patterns:
            if evaluate_dependencies(cond.dependencies, self.flags, file_states=self.file_states):
                all_installs.extend(cond.files)

        self.destroy()
        import inspect

        call_with_selections = False
        try:
            sig = inspect.signature(self.on_install_callback)
            has_varargs = any(
                p.kind == inspect.Parameter.VAR_POSITIONAL for p in sig.parameters.values()
            )
            if len(sig.parameters) >= 3 or has_varargs:
                call_with_selections = True
        except (ValueError, TypeError) as e:
            logger.debug(
                "Inspecting callback signature failed, falling back to default invocation: %s",
                e,
            )

        if call_with_selections:
            self.on_install_callback(all_installs, fomod_selections, self.flags)
        else:
            self.on_install_callback(all_installs)

    def _on_cancel(self) -> None:
        if self._finished:
            return
        self._finished = True
        self.destroy()
        if self.on_cancel_callback:
            self.on_cancel_callback()

    def _on_close_request(self, _window: Gtk.Window) -> bool:
        self._on_cancel()
        return True
