"""Drawing subsystem package entry point."""

from dunamodmanager.gui.drawing.cairo_primitives import (
    draw_gradient_rect,
    draw_pango_text,
    draw_pixbuf_fitted,
    draw_rounded_rect,
)
from dunamodmanager.gui.drawing.card_renderer import CardRenderer
from dunamodmanager.gui.drawing.chart_renderers import (
    copy_cairo_surface_to_clipboard,
    render_category_proportions,
    render_file_histogram,
    render_storage_allocation_bar,
)

__all__ = [
    "CardRenderer",
    "copy_cairo_surface_to_clipboard",
    "draw_gradient_rect",
    "draw_pango_text",
    "draw_pixbuf_fitted",
    "draw_rounded_rect",
    "render_category_proportions",
    "render_file_histogram",
    "render_storage_allocation_bar",
]
