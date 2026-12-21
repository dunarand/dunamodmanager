"""A start-aligned wrapping box for GTK runtimes without Adw.WrapBox."""

from collections.abc import Iterator

from gi.repository import Gdk, Gtk

from dunamodmanager.gui.utils.gtk_types import OrientationValue


class CompactWrapBox(Gtk.Widget):
    """Pack children at their natural widths and wrap each row independently."""

    def __init__(self, *, spacing: int) -> None:
        super().__init__(accessible_role=Gtk.AccessibleRole.GROUP)
        self._spacing = spacing
        self.connect("destroy", CompactWrapBox._unparent_children)

    def append(self, child: Gtk.Widget) -> None:
        child.insert_before(self, None)

    def _unparent_children(self) -> None:
        while child := self.get_first_child():
            child.unparent()

    def _visible_children(self) -> Iterator[Gtk.Widget]:
        child = self.get_first_child()
        while child is not None:
            if child.should_layout():
                yield child
            child = child.get_next_sibling()

    def get_unwrapped_width(self) -> int:
        """Measure the room needed to keep all visible controls on one line."""
        widths = [
            child.measure(Gtk.Orientation.HORIZONTAL, -1).natural
            for child in self._visible_children()
        ]
        return sum(widths) + self._spacing * max(0, len(widths) - 1)

    def _placements(self, width: int) -> Iterator[tuple[Gtk.Widget, int, int, int, int]]:
        x = y = line_height = 0
        for child in self._visible_children():
            natural_width = child.measure(Gtk.Orientation.HORIZONTAL, -1).natural
            child_width = min(natural_width, width) if width >= 0 else natural_width
            if width >= 0 and child.get_hexpand():
                child_width = width
            if width >= 0 and x > 0 and x + child_width > width:
                x = 0
                y += line_height + self._spacing
                line_height = 0

            child_height = child.measure(Gtk.Orientation.VERTICAL, child_width).natural
            yield child, x, y, child_width, child_height
            line_height = max(line_height, child_height)
            x += child_width + self._spacing

    def do_get_request_mode(self) -> Gtk.SizeRequestMode:
        return Gtk.SizeRequestMode.HEIGHT_FOR_WIDTH

    def do_measure(self, orientation: OrientationValue, for_size: int) -> tuple[int, int, int, int]:
        if orientation == Gtk.Orientation.HORIZONTAL:
            minimum = natural = 0
            for child in self._visible_children():
                size = child.measure(orientation, -1)
                minimum = max(minimum, size.minimum)
                natural = max(natural, size.natural)
            # Let the surrounding content determine the line length.
            return minimum, natural, -1, -1

        height = max((y + height for _, _, y, _, height in self._placements(for_size)), default=0)
        return height, height, -1, -1

    def do_size_allocate(self, width: int, height: int, baseline: int) -> None:
        rtl = self.get_direction() == Gtk.TextDirection.RTL
        for child, x, y, child_width, child_height in self._placements(width):
            allocation = Gdk.Rectangle()
            allocation.x = width - x - child_width if rtl else x
            allocation.y = y
            allocation.width = child_width
            allocation.height = child_height
            child.size_allocate(allocation, -1)
