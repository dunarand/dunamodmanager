"""Rounded image and aspect frame components with snapshot clipping.

Enforces smooth, consistent corner rounding on Gtk.Picture paintables and
their enclosing AspectFrame containers via GSK snapshot clipping, preventing
square rectangular images from overflowing card borders.
"""

from __future__ import annotations

import logging
from typing import Any

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gsk", "4.0")
from gi.repository import Graphene, Gsk, Gtk

from dunamodmanager.gui.constants import CARD_CORNER_RADIUS
from dunamodmanager.gui.utils.gtk_types import OrientationValue

logger = logging.getLogger(__name__)


class RoundedPicture(Gtk.Picture):
    """Gtk.Picture subclass that enforces rounded corner clipping on paintables."""

    def __init__(self, radius: float = CARD_CORNER_RADIUS, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._radius: float = float(radius)

    def do_snapshot(self, snapshot: Gtk.Snapshot) -> None:
        """Snapshot paintable clipped to a rounded rectangle."""
        w = float(self.get_width())
        h = float(self.get_height())
        if w > 0.0 and h > 0.0 and self._radius > 0.0:
            effective_radius = min(self._radius, w / 2.0, h / 2.0)
            rect = Graphene.Rect()
            rect.init(0.0, 0.0, w, h)
            rrect = Gsk.RoundedRect()
            rrect.init_from_rect(rect, effective_radius)
            snapshot.push_rounded_clip(rrect)
            Gtk.Picture.do_snapshot(self, snapshot)
            snapshot.pop()
        else:
            Gtk.Picture.do_snapshot(self, snapshot)


class RoundedAspectFrame(Gtk.AspectFrame):
    """AspectFrame with rounded clipping and consistent fixed-ratio height requests."""

    def __init__(
        self,
        xalign: float = 0.5,
        yalign: float = 0.5,
        ratio: float = 16.0 / 9.0,
        obey_child: bool = False,
        radius: float = CARD_CORNER_RADIUS,
        **kwargs: Any,
    ) -> None:
        super().__init__(
            xalign=xalign,
            yalign=yalign,
            ratio=ratio,
            obey_child=obey_child,
            **kwargs,
        )
        self._radius: float = float(radius)

    def do_measure(self, orientation: OrientationValue, for_size: int) -> tuple[int, int, int, int]:
        if orientation == Gtk.Orientation.VERTICAL and for_size >= 0 and not self.get_obey_child():
            # Older GTK measures only the child, so a placeholder without a paintable
            # can request less height than a loaded image.
            height = round(for_size / self.get_ratio())
            return height, height, -1, -1
        minimum, natural, _, _ = Gtk.AspectFrame.do_measure(self, orientation, for_size)
        return minimum, natural, -1, -1

    def do_snapshot(self, snapshot: Gtk.Snapshot) -> None:
        """Snapshot children clipped to a rounded rectangle."""
        w = float(self.get_width())
        h = float(self.get_height())
        if w > 0.0 and h > 0.0 and self._radius > 0.0:
            effective_radius = min(self._radius, w / 2.0, h / 2.0)
            rect = Graphene.Rect()
            rect.init(0.0, 0.0, w, h)
            rrect = Gsk.RoundedRect()
            rrect.init_from_rect(rect, effective_radius)
            snapshot.push_rounded_clip(rrect)
            Gtk.AspectFrame.do_snapshot(self, snapshot)
            snapshot.pop()
        else:
            Gtk.AspectFrame.do_snapshot(self, snapshot)


__all__ = [
    "RoundedAspectFrame",
    "RoundedPicture",
]
