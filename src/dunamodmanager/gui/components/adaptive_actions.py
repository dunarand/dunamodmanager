"""Allocate text and actions side by side only when both have room."""

from gi.repository import Adw, Gdk, Gtk

from dunamodmanager.gui.components.compact_wrap_box import CompactWrapBox
from dunamodmanager.gui.constants import SPACING_COMPACT
from dunamodmanager.gui.utils.gtk_types import OrientationValue


class AdaptiveActions(Gtk.Widget):
    """Keep child identity and focus while moving actions below readable text."""

    def __init__(self, text: Gtk.Widget, actions: Gtk.Widget) -> None:
        super().__init__(accessible_role=Gtk.AccessibleRole.GROUP)
        self.text = text
        self._actions = actions
        text.set_parent(self)
        actions.set_parent(self)
        self.connect("destroy", AdaptiveActions._release_children)

    def _release_children(self) -> None:
        while child := self.get_first_child():
            child.unparent()

    def _columns(self, width: int) -> tuple[int, int, bool]:
        action_width = 0
        child = self._actions.get_first_child()
        while child is not None:
            if child.should_layout():
                if action_width:
                    action_width += SPACING_COMPACT
                if isinstance(child, CompactWrapBox):
                    action_width += child.get_unwrapped_width()
                else:
                    action_width += child.measure(Gtk.Orientation.HORIZONTAL, -1).natural
            child = child.get_next_sibling()
        action_width += self._actions.get_margin_start() + self._actions.get_margin_end()
        settings = self.get_settings()
        readable = int(Adw.LengthUnit.to_px(Adw.LengthUnit.SP, 320, settings))
        stacked = width < readable + action_width + SPACING_COMPACT
        return (width if stacked else width - action_width - SPACING_COMPACT, action_width, stacked)

    def do_get_request_mode(self) -> Gtk.SizeRequestMode:
        return Gtk.SizeRequestMode.HEIGHT_FOR_WIDTH

    def do_measure(self, orientation: OrientationValue, for_size: int) -> tuple[int, int, int, int]:
        if orientation == Gtk.Orientation.HORIZONTAL:
            text = self.text.measure(orientation, -1)
            actions = self._actions.measure(orientation, -1)
            return (
                max(text.minimum, actions.minimum),
                text.natural + actions.natural + SPACING_COMPACT,
                -1,
                -1,
            )
        text_width, action_width, stacked = self._columns(for_size)
        text_height = self.text.measure(orientation, text_width).natural
        action_height = self._actions.measure(
            orientation, for_size if stacked else action_width
        ).natural
        height = (
            text_height + SPACING_COMPACT + action_height
            if stacked
            else max(text_height, action_height)
        )
        return height, height, -1, -1

    def do_size_allocate(self, width: int, height: int, baseline: int) -> None:
        text_width, action_width, stacked = self._columns(width)
        text_height = self.text.measure(Gtk.Orientation.VERTICAL, text_width).natural
        action_height = self._actions.measure(
            Gtk.Orientation.VERTICAL, width if stacked else action_width
        ).natural
        rtl = self.get_direction() == Gtk.TextDirection.RTL
        for child, x, y, w, h in (
            (self.text, 0, 0, text_width, text_height if stacked else height),
            (
                self._actions,
                0 if stacked else text_width + SPACING_COMPACT,
                text_height + SPACING_COMPACT if stacked else (height - action_height) // 2,
                width if stacked else action_width,
                action_height,
            ),
        ):
            rect = Gdk.Rectangle()
            rect.x = width - x - w if rtl else x
            rect.y, rect.width, rect.height = y, w, h
            child.size_allocate(rect, -1)
