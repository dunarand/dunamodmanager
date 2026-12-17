"""Custom User Tags Management Dialog for GTK 4 / libadwaita."""

import logging
import re
from typing import Any

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Gdk", "4.0")
gi.require_version("Pango", "1.0")
from gi.repository import Adw, Gdk, Gtk, Pango

from dunamodmanager.core.i18n import translate, translate_plural
from dunamodmanager.core.manager import ModManager
from dunamodmanager.gui import symbolic_icons as icons
from dunamodmanager.gui.utils.async_helpers import run_in_background
from dunamodmanager.gui.utils.keybindings import bind_escape_to_close
from dunamodmanager.gui.utils.markup import make_plain_toast, safe_markup_escape

logger = logging.getLogger(__name__)

_DOT_CSS_CACHE: dict[tuple[int, str], Gtk.CssProvider] = {}


def _sanitize_dot_color_key(color_hex: str) -> str:
    """Return a CSS-safe lowercase suffix for a tag dot color literal."""
    cleaned = re.sub(r"[^a-zA-Z0-9_-]", "-", color_hex.strip().lstrip("#")).strip("-").lower()
    return cleaned or "default"


def _apply_dot_color_style(dot: Gtk.Box, color_hex: str, old_cls: str | None = None) -> str | None:
    """Apply a display-scoped CSS class for a tag dot color and return the class name."""
    cls_name = f"tag-dot-{_sanitize_dot_color_key(color_hex)}"
    if old_cls and old_cls != cls_name:
        dot.remove_css_class(old_cls)
    display = dot.get_display() or Gdk.Display.get_default()
    if display is None:
        return None
    cache_key = (id(display), cls_name)
    if cache_key not in _DOT_CSS_CACHE:
        provider = Gtk.CssProvider()
        css = f"""
        .{cls_name} {{
            background-color: {color_hex};
            border-radius: 9999px;
            border: 2px solid rgba(255, 255, 255, 0.4);
            min-width: 14px;
            min-height: 14px;
        }}
        """
        try:
            provider.load_from_string(css)
            Gtk.StyleContext.add_provider_for_display(
                display, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
            )
            _DOT_CSS_CACHE[cache_key] = provider
        except Exception as e:
            logger.debug("Failed to apply CSS provider to tag dot: %s", e)
            return None
    dot.add_css_class(cls_name)
    return cls_name


TAG_PRESET_COLORS = [
    "#3584e4",  # Blue
    "#26a269",  # Green
    "#e5a50a",  # Yellow
    "#c64600",  # Orange
    "#e01b24",  # Red
    "#9141ac",  # Purple
    "#613583",  # Dark Purple
    "#63452c",  # Brown
    "#77767b",  # Gray
]


def _hex_to_rgba(hex_color: str) -> Gdk.RGBA:
    rgba = Gdk.RGBA()
    if not rgba.parse(hex_color):
        rgba.parse("#3584e4")
    return rgba


def _rgba_to_hex(rgba: Gdk.RGBA) -> str:
    r = int(max(0.0, min(1.0, rgba.red)) * 255)
    g = int(max(0.0, min(1.0, rgba.green)) * 255)
    b = int(max(0.0, min(1.0, rgba.blue)) * 255)
    return f"#{r:02x}{g:02x}{b:02x}"


class TagsDialog(Adw.Window):
    """Modal dialog allowing users to manage user tags, descriptions, colors,
    and mod assignments."""

    _instance: Any = None

    @classmethod
    def open(
        cls,
        game_name: str,
        manager: ModManager,
        mod_uid: str | None = None,
        mod_title: str | None = None,
        mod_uids: list[str] | None = None,
        parent_window: Gtk.Window | None = None,
        on_tags_updated: Any = None,
        **kwargs: Any,
    ) -> Any:
        """Open or focus the singleton TagsDialog instance."""
        target_ids = mod_uids or ([mod_uid] if mod_uid else [])
        if cls._instance is not None:
            inst = cls._instance
            if parent_window:
                inst.set_transient_for(parent_window)
            inst.game_name = game_name
            inst.manager = manager
            inst.mod_uids = target_ids
            inst.mod_uid = mod_uid or (target_ids[0] if len(target_ids) == 1 else None)
            inst.mod_title = mod_title
            inst.on_tags_updated = on_tags_updated
            if len(target_ids) > 1:
                inst.set_title(translate("ui.tags.title_multiple", count=len(target_ids)))
                sub_val = translate("ui.tags.selected_count", count=len(target_ids))
                inst.sub_lbl.set_label(sub_val)
                inst.sub_lbl.set_tooltip_text(sub_val)
            else:
                inst.set_title(
                    translate("ui.tags.title_for_mod", mod=mod_title)
                    if mod_title
                    else translate("ui.tags.title")
                )
                sub_val = mod_title if mod_title else game_name
                inst.sub_lbl.set_label(sub_val)
                inst.sub_lbl.set_tooltip_text(sub_val)
            inst.refresh_tags()
            inst.present()
            return inst

        win = cls(
            game_name=game_name,
            manager=manager,
            mod_uid=mod_uid,
            mod_title=mod_title,
            mod_uids=target_ids,
            parent_window=parent_window,
            on_tags_updated=on_tags_updated,
            **kwargs,
        )
        win.present()
        return win

    def __init__(
        self,
        game_name: str,
        manager: ModManager,
        mod_uid: str | None = None,
        mod_title: str | None = None,
        mod_uids: list[str] | None = None,
        parent_window: Gtk.Window | None = None,
        on_tags_updated: Any = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        TagsDialog._instance = self
        self._closed = False
        self._refresh_generation = 0
        self.connect("close-request", self._on_dialog_close)
        self.connect("destroy", self._on_dialog_destroy)

        self.game_name = game_name
        self.manager = manager
        self.mod_uids = mod_uids or ([mod_uid] if mod_uid else [])
        self.mod_uid = mod_uid or (self.mod_uids[0] if len(self.mod_uids) == 1 else None)
        self.mod_title = mod_title
        self.on_tags_updated = on_tags_updated
        self._selected_color: str = TAG_PRESET_COLORS[0]
        self._rows_by_tag_id: dict[str, dict[str, Any]] = {}

        if parent_window:
            self.set_transient_for(parent_window)

        if len(self.mod_uids) > 1:
            title_text = translate("ui.tags.title_multiple", count=len(self.mod_uids))
            sub_text = translate("ui.tags.selected_count", count=len(self.mod_uids))
        else:
            title_text = (
                translate("ui.tags.title_for_mod", mod=mod_title)
                if mod_title
                else translate("ui.tags.title")
            )
            sub_text = mod_title if mod_title else game_name

        self.set_title(title_text)
        self.set_default_size(560, 520)
        self.set_size_request(460, 380)
        bind_escape_to_close(self)

        self.toast_overlay = Adw.ToastOverlay()
        self.set_content(self.toast_overlay)

        main_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.toast_overlay.set_child(main_box)

        # Header Bar
        header = Adw.HeaderBar()
        header.set_show_end_title_buttons(True)
        title_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        title_lbl = Gtk.Label(label=translate("ui.tags.title"))
        title_lbl.add_css_class("heading")
        title_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        self.sub_lbl = Gtk.Label(label=sub_text)
        self.sub_lbl.add_css_class("caption")
        self.sub_lbl.add_css_class("dim-label")
        self.sub_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        self.sub_lbl.set_tooltip_text(sub_text)
        title_box.append(title_lbl)
        title_box.append(self.sub_lbl)
        header.set_title_widget(title_box)

        main_box.append(header)

        # Tag creation container (Card-like, single row)
        create_frame = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        create_frame.add_css_class("card")
        create_frame.set_margin_start(16)
        create_frame.set_margin_end(16)
        create_frame.set_margin_top(12)
        create_frame.set_margin_bottom(10)
        create_frame.set_valign(Gtk.Align.CENTER)

        # 1. Tag name entry
        self.tag_name_entry = Gtk.Entry()
        self.tag_name_entry.set_placeholder_text(translate("ui.tags.quick_create_placeholder"))
        self.tag_name_entry.set_hexpand(True)
        self.tag_name_entry.connect("activate", lambda _: self._on_quick_create())
        create_frame.append(self.tag_name_entry)

        # 2. Description entry
        self.tag_desc_entry = Gtk.Entry()
        self.tag_desc_entry.set_placeholder_text(translate("ui.tags.edit_dialog.description_label"))
        self.tag_desc_entry.set_hexpand(True)
        self.tag_desc_entry.connect("activate", lambda _: self._on_quick_create())
        create_frame.append(self.tag_desc_entry)

        # 3. Color picker
        self._color_dialog_btn: Any = None
        color_tooltip = translate("ui.tags.choose_color_tooltip")
        if hasattr(Gtk, "ColorDialogButton"):
            color_dialog = Gtk.ColorDialog()
            self._color_dialog_btn = Gtk.ColorDialogButton(dialog=color_dialog)
            self._color_dialog_btn.set_rgba(_hex_to_rgba(self._selected_color))
            self._color_dialog_btn.set_tooltip_text(color_tooltip)
            self._color_dialog_btn.update_property([Gtk.AccessibleProperty.LABEL], [color_tooltip])
            self._color_dialog_btn.set_valign(Gtk.Align.CENTER)
            self._color_dialog_btn.connect(
                "notify::rgba",
                lambda btn, _: self._set_creation_color(_rgba_to_hex(btn.get_rgba())),
            )
            create_frame.append(self._color_dialog_btn)
        elif hasattr(Gtk, "ColorButton"):
            self._color_dialog_btn = Gtk.ColorButton.new_with_rgba(
                _hex_to_rgba(self._selected_color)
            )
            self._color_dialog_btn.set_tooltip_text(color_tooltip)
            self._color_dialog_btn.update_property([Gtk.AccessibleProperty.LABEL], [color_tooltip])
            self._color_dialog_btn.set_valign(Gtk.Align.CENTER)
            self._color_dialog_btn.connect(
                "color-set",
                lambda btn: self._set_creation_color(_rgba_to_hex(btn.get_rgba())),
            )
            create_frame.append(self._color_dialog_btn)

        # 4. Add Tag button
        add_tooltip = translate("ui.tags.quick_create_btn")
        btn_add = Gtk.Button(child=icons.create_symbolic_icon(icons.ADD))
        btn_add.add_css_class("suggested-action")
        btn_add.set_tooltip_text(add_tooltip)
        btn_add.update_property([Gtk.AccessibleProperty.LABEL], [add_tooltip])
        btn_add.set_valign(Gtk.Align.CENTER)
        btn_add.connect("clicked", lambda _: self._on_quick_create())
        create_frame.append(btn_add)

        main_box.append(create_frame)

        # Main List
        scrolled = Gtk.ScrolledWindow()
        scrolled.set_vexpand(True)
        scrolled.set_hexpand(True)
        scrolled.set_margin_start(16)
        scrolled.set_margin_end(16)
        scrolled.set_margin_bottom(16)

        self.list_box = Gtk.ListBox()
        self.list_box.add_css_class("boxed-list")
        self.list_box.set_selection_mode(Gtk.SelectionMode.NONE)
        scrolled.set_child(self.list_box)
        main_box.append(scrolled)

        self.refresh_tags()

    def _set_creation_color(self, color_hex: str) -> None:
        self._selected_color = color_hex
        if self._color_dialog_btn and hasattr(self._color_dialog_btn, "set_rgba"):
            self._color_dialog_btn.set_rgba(_hex_to_rgba(color_hex))

    def _on_dialog_close(self, _win: Any) -> bool:
        self._closed = True
        TagsDialog._instance = None
        self._rows_by_tag_id.clear()
        cb = self.on_tags_updated
        self.on_tags_updated = None
        if cb:
            cb()
        return False

    def _on_dialog_destroy(self, *_args: Any) -> None:
        self._closed = True
        self._refresh_generation += 1
        if TagsDialog._instance is self:
            TagsDialog._instance = None
        self.on_tags_updated = None

    def show_toast(self, message: str) -> None:
        self.toast_overlay.add_toast(make_plain_toast(message, timeout=3))

    def refresh_tags(self) -> None:
        """Load all game tags and active mod tags."""
        self._refresh_generation += 1
        gen = self._refresh_generation
        game_name = self.game_name
        mod_uids = list(self.mod_uids)
        mod_uid = self.mod_uid
        manager = self.manager

        def _task():
            all_tags = manager.get_tags(game_name)
            assigned_ids: set[str] = set()
            all_assigned_ids: set[str] = set()
            if mod_uids:
                all_tag_ids = {str(t["tag_id"]) for t in all_tags}
                all_mod_tags = manager.get_all_mod_tags(game_name)
                per_mod: dict[str, set[str]] = {}
                for m_id in mod_uids:
                    mod_tags = all_mod_tags.get(m_id, [])
                    per_mod[m_id] = {str(t.get("tag_id", "")) for t in mod_tags}
                    assigned_ids.update(per_mod[m_id])

                for tid in all_tag_ids:
                    if all(tid in per_mod.get(m_id, set()) for m_id in mod_uids):
                        all_assigned_ids.add(tid)
            elif mod_uid:
                assigned_tags = manager.get_tags_for_mod(game_name, mod_uid)
                assigned_ids = {str(t["tag_id"]) for t in assigned_tags}
                all_assigned_ids = set(assigned_ids)
            return all_tags, assigned_ids, all_assigned_ids

        def _success(result):
            if self._closed or self._refresh_generation != gen:
                return
            all_tags, assigned_ids, all_assigned_ids = result
            self._render_tags(all_tags, assigned_ids, all_assigned_ids)

        def _error(err):
            logger.error(f"Failed to load tags: {err}")
            if self._closed or self._refresh_generation != gen:
                return
            self.show_toast(translate("ui.tags.toasts.load_error", error=err))

        run_in_background(_task, _success, _error)

    def _render_tags(
        self,
        all_tags: list[dict[str, Any]],
        assigned_ids: set[str],
        all_assigned_ids: set[str] | None = None,
    ) -> None:
        self._rows_by_tag_id.clear()
        while child := self.list_box.get_first_child():
            self.list_box.remove(child)

        if not all_tags:
            row = Adw.ActionRow(
                title=translate("ui.tags.no_tags_title"),
                subtitle=translate("ui.tags.no_tags_subtitle"),
            )
            self.list_box.append(row)
            return

        for tag in all_tags:
            tid = str(tag["tag_id"])
            name = str(tag["name"])
            color = str(tag.get("color", "#3584e4"))
            desc = str(tag.get("description", "") or "")
            is_system = bool(
                tag.get("is_system", 0)
                if isinstance(tag, dict)
                else (tag["is_system"] if "is_system" in tag.keys() else 0)
            )

            row = Adw.ActionRow(title=safe_markup_escape(name))
            sub_parts = []
            if desc:
                sub_parts.append(safe_markup_escape(desc))
            if is_system:
                sub_parts.append(translate("ui.tags.system_tag"))
            if sub_parts:
                row.set_subtitle(" • ".join(sub_parts))
            row.set_activatable(False)

            dot = Gtk.Box()
            dot.set_size_request(14, 14)
            dot.set_valign(Gtk.Align.CENTER)
            dot.set_halign(Gtk.Align.CENTER)
            dot.set_margin_start(4)
            dot.set_margin_end(4)
            dot_css_class = _apply_dot_color_style(dot, color)

            row.add_prefix(dot)

            is_hidden = bool(tag.get("is_hidden", 0))

            actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            actions.set_valign(Gtk.Align.CENTER)

            if self.mod_uids or self.mod_uid:
                chk = Gtk.CheckButton()
                if len(self.mod_uids) > 1:
                    all_ass = all_assigned_ids is not None and tid in all_assigned_ids
                    any_ass = tid in assigned_ids
                    if all_ass:
                        chk.set_active(True)
                    elif any_ass:
                        chk.set_inconsistent(True)
                    else:
                        chk.set_active(False)
                    chk_label = translate(
                        "ui.tags.toggle_tag_tooltip",
                        name=name,
                        count=len(self.mod_uids),
                    )
                else:
                    chk.set_active(tid in assigned_ids)
                    chk_label = translate("ui.tags.assign_tag_tooltip", name=name)

                chk.set_tooltip_text(chk_label)
                chk.update_property([Gtk.AccessibleProperty.LABEL], [chk_label])

                chk.connect(
                    "toggled",
                    lambda btn, t_id=tid, nm=name: self._on_tag_toggled(btn.get_active(), t_id, nm),
                )
                actions.append(chk)

            btn_hide = Gtk.Button()
            btn_hide.set_child(icons.create_symbolic_icon(icons.HIDE if is_hidden else icons.SHOW))
            btn_hide.add_css_class("flat")
            if is_hidden:
                btn_hide.add_css_class("warning")
                hide_tip = translate("ui.tags.tag_hidden_tooltip", name=name)
            else:
                btn_hide.add_css_class("dim-label")
                hide_tip = translate("ui.tags.tag_visible_tooltip", name=name)
            btn_hide.set_tooltip_text(hide_tip)
            btn_hide.update_property([Gtk.AccessibleProperty.LABEL], [hide_tip])

            self._rows_by_tag_id[tid] = {
                "row": row,
                "dot": dot,
                "dot_css_class": dot_css_class,
                "btn_hide": btn_hide,
                "name": name,
                "desc": desc,
                "color": color,
                "is_hidden": is_hidden,
                "is_system": is_system,
            }

            def _on_toggle_hide_clicked(_btn: Gtk.Button, t_id=tid):
                info = self._rows_by_tag_id.get(t_id, {})
                cur_h = info.get("is_hidden", False)
                nm = info.get("name", "")

                def _task():
                    self.manager.update_tag(self.game_name, t_id, is_hidden=not cur_h)

                def _success(_):
                    if self._closed:
                        return
                    new_h = not cur_h
                    info["is_hidden"] = new_h
                    btn_h = info.get("btn_hide")
                    if btn_h:
                        btn_h.set_child(
                            icons.create_symbolic_icon(icons.HIDE if new_h else icons.SHOW)
                        )
                        if new_h:
                            btn_h.remove_css_class("dim-label")
                            btn_h.add_css_class("warning")
                            tip_h = translate("ui.tags.tag_hidden_tooltip", name=nm)
                        else:
                            btn_h.remove_css_class("warning")
                            btn_h.add_css_class("dim-label")
                            tip_h = translate("ui.tags.tag_visible_tooltip", name=nm)
                        btn_h.set_tooltip_text(tip_h)
                        btn_h.update_property([Gtk.AccessibleProperty.LABEL], [tip_h])
                    st = (
                        translate("ui.tags.status_hidden_default")
                        if new_h
                        else translate("ui.tags.status_visible_default")
                    )
                    self.show_toast(translate("ui.tags.toasts.status_updated", name=nm, status=st))
                    if self.on_tags_updated:
                        self.on_tags_updated()

                def _error(err):
                    if not self._closed:
                        self.show_toast(translate("ui.tags.toasts.update_failed", error=err))

                run_in_background(_task, _success, _error)

            btn_hide.connect("clicked", _on_toggle_hide_clicked)
            actions.append(btn_hide)

            edit_tip = translate("ui.tags.edit_tooltip")
            btn_edit = icons.create_symbolic_button(icons.EDIT, tooltip_text=edit_tip)
            btn_edit.update_property([Gtk.AccessibleProperty.LABEL], [edit_tip])
            btn_edit.connect(
                "clicked",
                lambda _, t_id=tid: self._on_edit_tag_clicked(t_id),
            )
            actions.append(btn_edit)

            if not is_system:
                del_tip = translate("ui.tags.delete_tooltip")
                btn_del = icons.create_symbolic_button(
                    icons.DELETE,
                    css_classes=["destructive-action"],
                    tooltip_text=del_tip,
                )
                btn_del.update_property([Gtk.AccessibleProperty.LABEL], [del_tip])
                btn_del.connect(
                    "clicked", lambda _, t_id=tid, nm=name: self._confirm_delete_tag(t_id, nm)
                )
                actions.append(btn_del)

            row.add_suffix(actions)
            self.list_box.append(row)

    def _on_edit_tag_clicked(self, tag_id: str) -> None:
        """Opens dialog to edit tag name, description, and color."""
        info = self._rows_by_tag_id.get(tag_id, {})
        current_name = info.get("name", "")
        current_color = info.get("color", "#3584e4")
        current_desc = info.get("desc", "")

        edit_win = Adw.Window()
        edit_win.set_title(translate("ui.tags.edit_dialog.window_title", name=current_name))
        edit_win.set_transient_for(self)
        edit_win.set_modal(True)
        edit_win.set_default_size(440, 360)
        edit_win.set_size_request(380, 280)

        # Handle Escape key to close
        key_ctrl = Gtk.EventControllerKey()

        def _on_key_pressed(_ctrl: Any, keyval: int, _keycode: int, _state: Any) -> bool:
            if keyval == Gdk.KEY_Escape:
                edit_win.close()
                return True
            return False

        key_ctrl.connect("key-pressed", _on_key_pressed)
        edit_win.add_controller(key_ctrl)

        toolbar_view = Adw.ToolbarView()
        edit_win.set_content(toolbar_view)

        header = Adw.HeaderBar()
        header.set_show_end_title_buttons(False)
        header.set_show_start_title_buttons(False)

        btn_cancel = Gtk.Button(label=translate("ui.common.cancel"))
        btn_cancel.connect("clicked", lambda _: edit_win.close())
        header.pack_start(btn_cancel)

        btn_save = Gtk.Button(label=translate("ui.common.save"))
        btn_save.add_css_class("suggested-action")
        header.pack_end(btn_save)
        toolbar_view.add_top_bar(header)

        page = Adw.PreferencesPage()
        group = Adw.PreferencesGroup(
            title=translate("ui.tags.edit_dialog.title"),
            description=translate("ui.tags.edit_dialog.description_label"),
        )
        page.add(group)

        is_system = bool(info.get("is_system", False))

        name_row = Adw.EntryRow(title=translate("ui.tags.edit_dialog.name_label"))
        name_row.set_text(current_name)
        if is_system:
            name_row.set_sensitive(False)
            name_row.set_tooltip_text(translate("ui.tags.edit_dialog.system_tag_tooltip"))
        group.add(name_row)

        desc_row = Adw.EntryRow(title=translate("ui.tags.edit_dialog.description_label"))
        desc_row.set_text(current_desc)
        group.add(desc_row)

        color_row = Adw.ActionRow(
            title=translate("ui.tags.edit_dialog.color_label"),
            subtitle=translate("ui.tags.edit_dialog.color_subtitle"),
        )
        chosen_color = [current_color]
        if hasattr(Gtk, "ColorDialogButton"):
            color_dialog = Gtk.ColorDialog()
            col_btn = Gtk.ColorDialogButton(dialog=color_dialog)
            col_btn.set_rgba(_hex_to_rgba(current_color))
            col_btn.set_valign(Gtk.Align.CENTER)
            col_btn.connect(
                "notify::rgba",
                lambda btn, _: chosen_color.__setitem__(0, _rgba_to_hex(btn.get_rgba())),
            )
            color_row.add_suffix(col_btn)
        elif hasattr(Gtk, "ColorButton"):
            col_btn = Gtk.ColorButton.new_with_rgba(_hex_to_rgba(current_color))
            col_btn.set_valign(Gtk.Align.CENTER)
            col_btn.connect(
                "color-set",
                lambda btn: chosen_color.__setitem__(0, _rgba_to_hex(btn.get_rgba())),
            )
            color_row.add_suffix(col_btn)
        group.add(color_row)

        toolbar_view.set_content(page)

        def _do_save(_):
            new_name = name_row.get_text().strip()
            if not is_system and not new_name:
                return
            new_desc = desc_row.get_text().strip()
            new_col = chosen_color[0]
            game_name = self.game_name
            manager = self.manager

            def _task():
                manager.update_tag(
                    game_name,
                    tag_id,
                    name=None if is_system else new_name,
                    color=new_col,
                    description=new_desc,
                )

            def _success(_):
                edit_win.close()
                if self._closed or self.game_name != game_name:
                    return
                self.show_toast(translate("ui.tags.toasts.updated", name=new_name))
                inf = self._rows_by_tag_id.get(tag_id)
                if inf:
                    inf["name"] = new_name
                    inf["desc"] = new_desc
                    inf["color"] = new_col
                    r = inf.get("row")
                    if r:
                        r.set_title(safe_markup_escape(new_name))
                        if new_desc:
                            r.set_subtitle(safe_markup_escape(new_desc))
                        else:
                            r.set_subtitle("")
                    dot = inf.get("dot")
                    if dot:
                        inf["dot_css_class"] = _apply_dot_color_style(
                            dot, new_col, inf.get("dot_css_class")
                        )
                else:
                    self.refresh_tags()
                if self.on_tags_updated:
                    self.on_tags_updated()

            def _error(err):
                if self._closed:
                    return
                self.show_toast(translate("ui.tags.toasts.update_failed", error=err))

            run_in_background(_task, _success, _error)

        name_row.connect("entry-activated", _do_save)
        desc_row.connect("entry-activated", _do_save)
        btn_save.connect("clicked", _do_save)

        edit_win.present()

    def _on_quick_create(self) -> None:
        name = self.tag_name_entry.get_text().strip()
        if not name:
            return
        desc = self.tag_desc_entry.get_text().strip()
        color = self._selected_color
        self.tag_name_entry.set_text("")
        self.tag_desc_entry.set_text("")
        game_name = self.game_name
        target_ids = (
            list(self.mod_uids) if self.mod_uids else ([self.mod_uid] if self.mod_uid else [])
        )
        manager = self.manager

        def _task():
            tid = manager.create_tag(game_name, name, color=color, description=desc)
            if target_ids:
                manager.add_mod_tags_batch(game_name, target_ids, tid)

        def _success(_res):
            if self._closed or self.game_name != game_name:
                return
            self.show_toast(translate("ui.tags.toasts.created", name=name))
            self.refresh_tags()
            if self.on_tags_updated:
                self.on_tags_updated()

        def _error(err):
            if self._closed:
                return
            self.show_toast(translate("ui.tags.toasts.create_failed", error=err))

        run_in_background(_task, _success, _error)

    def _on_tag_toggled(self, active: bool, tag_id: str, tag_name: str) -> None:
        target_ids = (
            list(self.mod_uids) if self.mod_uids else ([self.mod_uid] if self.mod_uid else [])
        )
        if not target_ids:
            return
        game_name = self.game_name
        manager = self.manager

        logger.info(
            "TagsDialog: toggling tag '%s' (id=%s) active=%s for %d mods: %s",
            tag_name,
            tag_id,
            active,
            len(target_ids),
            target_ids,
        )

        def _task():
            if active:
                manager.add_mod_tags_batch(game_name, target_ids, tag_id)
                if tag_id == "system_adult":
                    for mid in target_ids:
                        manager.set_mod_adult_status(game_name, mid, True)
            else:
                manager.remove_mod_tags_batch(game_name, target_ids, tag_id)
                if tag_id == "system_adult":
                    for mid in target_ids:
                        manager.set_mod_adult_status(game_name, mid, False)

        def _success(_res):
            if self._closed or self.game_name != game_name:
                return
            st = (
                translate("ui.tags.status_assigned")
                if active
                else translate("ui.tags.status_removed")
            )
            if len(target_ids) > 1:
                self.show_toast(
                    translate_plural(
                        "ui.tags.toasts.applied_to_mods",
                        len(target_ids),
                        status=st,
                        tag=tag_name,
                    )
                )
            else:
                self.show_toast(translate("ui.tags.toasts.applied_single", status=st, tag=tag_name))
            self.refresh_tags()
            if self.on_tags_updated:
                self.on_tags_updated()

        def _error(err):
            logger.error("TagsDialog: failed to toggle tag '%s' (id=%s): %s", tag_name, tag_id, err)
            if self._closed:
                return
            self.show_toast(translate("ui.tags.toasts.update_failed", error=err))

        run_in_background(_task, _success, _error)

    def _confirm_delete_tag(self, tag_id: str, tag_name: str) -> None:
        """Prompt for confirmation before deleting a user tag across all mods."""
        heading = translate("ui.tags.delete_tooltip")
        body = tag_name
        is_alert_dialog = hasattr(Adw, "AlertDialog")
        if is_alert_dialog:
            dialog: Any = Adw.AlertDialog.new(heading, body)
        else:
            dialog = Adw.MessageDialog(transient_for=self, heading=heading, body=body)
        dialog.add_response("cancel", translate("ui.common.cancel"))
        dialog.add_response("delete", translate("ui.common.delete"))
        dialog.set_response_appearance("delete", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")

        def _on_response(_dlg: Any, response: str) -> None:
            if response == "delete":
                self._on_delete_tag(tag_id, tag_name)

        dialog.connect("response", _on_response)
        if is_alert_dialog:
            dialog.present(self)
        else:
            dialog.present()

    def _on_delete_tag(self, tag_id: str, tag_name: str) -> None:
        def _task():
            self.manager.delete_tag(self.game_name, tag_id)

        def _success(_res):
            if self._closed:
                return
            self.show_toast(translate("ui.tags.toasts.deleted", name=tag_name))
            inf = self._rows_by_tag_id.pop(tag_id, None)
            if inf and inf.get("row"):
                self.list_box.remove(inf["row"])
            else:
                self.refresh_tags()
            if self.on_tags_updated:
                self.on_tags_updated()

        def _error(err):
            if not self._closed:
                self.show_toast(translate("ui.tags.toasts.delete_failed", error=err))

        run_in_background(_task, _success, _error)
