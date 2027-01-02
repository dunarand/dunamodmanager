"""Reusable Tag Chip widget for user mod tags and metadata in GTK 4 / libadwaita."""

import logging
import re
from collections.abc import Callable
from typing import Any

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Gdk", "4.0")
from gi.repository import Gdk, Gtk

from dunamodmanager.core.i18n import translate as t
from dunamodmanager.gui import symbolic_icons as icons

logger = logging.getLogger(__name__)

_CHIP_CSS_CACHE: dict[tuple[int, str], Gtk.CssProvider] = {}


def _sanitize_css_color_key(color_hex: str) -> str:
    """Return a CSS-safe lowercase suffix for a color literal."""
    cleaned = re.sub(r"[^a-zA-Z0-9_-]", "-", color_hex.strip().lstrip("#")).strip("-").lower()
    return cleaned or "default"


class TagChip(Gtk.Box):
    """
    A compact tag chip displaying a label, optional color styling, description tooltip,
    and optional removal / selection / click actions.
    """

    def __init__(
        self,
        tag_name: str,
        color: str | None = None,
        description: str | None = None,
        removable: bool = False,
        is_selected: bool = False,
        is_clickable: bool = False,
        on_clicked: Callable[..., None] | None = None,
        on_removed: Callable[..., None] | None = None,
        on_tag_context_menu: Callable[..., None] | None = None,
        **kwargs: Any,
    ) -> None:
        interactive = bool(is_clickable or on_clicked)
        if interactive and "accessible_role" not in kwargs:
            kwargs["accessible_role"] = Gtk.AccessibleRole.BUTTON
        super().__init__(orientation=Gtk.Orientation.HORIZONTAL, spacing=4, **kwargs)
        self.add_css_class("tag-chip")
        self.tag_name = tag_name
        self.color = color or "#3584e4"
        self.description = description or ""
        self.on_clicked = on_clicked
        self.on_removed = on_removed
        self.on_tag_context_menu = on_tag_context_menu
        self._removable = removable
        self._is_selected = is_selected
        self._interactive = interactive
        self._color_css_class: str | None = None

        self.label = Gtk.Label(label=tag_name)
        self.label.set_valign(Gtk.Align.CENTER)
        self.append(self.label)

        # Dynamic Color Styling
        if color:
            self._apply_color_style(color)

        # Tooltip with description if available
        self._update_tooltip()

        if interactive:
            self.set_focusable(True)
            self.update_property([Gtk.AccessibleProperty.LABEL], [tag_name])
            click_gesture = Gtk.GestureClick.new()
            click_gesture.connect("released", self._on_chip_clicked)
            self.add_controller(click_gesture)
            key_ctrl = Gtk.EventControllerKey.new()
            key_ctrl.connect("key-pressed", self._on_chip_key_pressed)
            self.add_controller(key_ctrl)
            self.set_cursor_from_name("pointer")

        if is_selected:
            self.set_selected(True)

        if removable:
            del_tooltip = t(
                "ui.common.remove_tag_tooltip",
                tag_name=tag_name,
            )
            del_btn = icons.create_symbolic_button(
                icons.REMOVE_CHIP,
                css_classes=["circular"],
                tooltip_text=del_tooltip,
            )
            del_btn.update_property([Gtk.AccessibleProperty.LABEL], [del_tooltip])
            del_btn.set_valign(Gtk.Align.CENTER)
            del_btn.connect("clicked", self._on_remove_clicked)
            self.append(del_btn)

    def _apply_color_style(self, color_hex: str) -> None:
        """Apply dynamic colored border, background alpha, and text color."""
        cls_name = f"tag-chip-{_sanitize_css_color_key(color_hex)}"
        if self._color_css_class and self._color_css_class != cls_name:
            self.remove_css_class(self._color_css_class)
        display = self.get_display() or Gdk.Display.get_default()
        if display is None:
            return
        cache_key = (id(display), cls_name)
        if cache_key not in _CHIP_CSS_CACHE:
            provider = Gtk.CssProvider()
            css = f"""
            .{cls_name} {{
                background-color: alpha({color_hex}, 0.15);
                color: {color_hex};
                border: 1px solid alpha({color_hex}, 0.35);
            }}
            .{cls_name}:hover {{
                background-color: alpha({color_hex}, 0.25);
                border-color: {color_hex};
            }}
            .{cls_name}.selected {{
                background-color: {color_hex};
                color: #ffffff;
                border-color: {color_hex};
            }}
            .{cls_name}.selected label {{
                color: #ffffff;
                font-weight: 600;
            }}
            """
            try:
                provider.load_from_string(css)
                Gtk.StyleContext.add_provider_for_display(
                    display, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
                )
                _CHIP_CSS_CACHE[cache_key] = provider
            except Exception as e:
                logger.debug("Failed to apply dynamic CSS provider to tag chip: %s", e)
                return
        self.add_css_class(cls_name)
        self._color_css_class = cls_name

    def _update_tooltip(self) -> None:
        if self.description:
            self.set_tooltip_text(self.description)
            if getattr(self, "_interactive", False):
                self.update_property([Gtk.AccessibleProperty.DESCRIPTION], [self.description])
        else:
            self.set_tooltip_text(self.tag_name)
            if getattr(self, "_interactive", False):
                self.update_property([Gtk.AccessibleProperty.DESCRIPTION], [""])

    def set_description(self, desc: str) -> None:
        """Update tag description and refresh tooltip."""
        self.description = desc
        self._update_tooltip()

    def configure(
        self,
        tag_name: str,
        color: str | None = None,
        description: str | None = None,
    ) -> None:
        """Update tag label, color styling, and tooltip in-place for widget reuse."""
        if self.tag_name != tag_name:
            self.tag_name = tag_name
            self.label.set_text(tag_name)
            if getattr(self, "_interactive", False):
                self.update_property([Gtk.AccessibleProperty.LABEL], [tag_name])
        new_color = color or "#3584e4"
        if self.color != new_color or self._color_css_class is None:
            self.color = new_color
            self._apply_color_style(new_color)
        new_desc = description or ""
        if self.description != new_desc:
            self.description = new_desc
        self._update_tooltip()

    def set_selected(self, selected: bool) -> None:
        """Set active selected state for filter toggles."""
        self._is_selected = selected
        if selected:
            self.add_css_class("selected")
        else:
            self.remove_css_class("selected")

    def is_selected(self) -> bool:
        return self._is_selected

    def _on_chip_key_pressed(
        self,
        _ctrl: Gtk.EventControllerKey,
        keyval: int,
        _keycode: int,
        state: Gdk.ModifierType,
    ) -> bool:
        mods = state & (Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.ALT_MASK)
        if mods:
            return False
        if keyval in (Gdk.KEY_Return, Gdk.KEY_KP_Enter, Gdk.KEY_space):
            self._on_chip_clicked()
            return True
        return False

    def _on_chip_clicked(
        self,
        _gesture: Gtk.GestureClick | None = None,
        _n_press: int = 1,
        _x: float = 0.0,
        _y: float = 0.0,
    ) -> None:
        if self.on_clicked:
            self.on_clicked(self.tag_name)

    def _on_remove_clicked(self, _btn: Gtk.Button) -> None:
        if self.on_removed:
            self.on_removed(self.tag_name)
