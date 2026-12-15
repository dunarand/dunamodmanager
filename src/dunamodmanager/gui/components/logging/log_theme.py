"""Shared WCAG AA theme-aware log text-tag palette helpers."""

from __future__ import annotations

from typing import Any


def get_log_tag_palette(
    style_manager: Any, *, include_source_and_tag: bool = False
) -> dict[str, str]:
    """Return WCAG AA theme-aware foreground colors for log buffer tags."""
    is_dark = bool(style_manager and style_manager.get_dark())
    is_hc = bool(style_manager and style_manager.get_high_contrast())

    if is_dark:
        if is_hc:
            palette = {
                "level_debug": "#deddda",
                "level_info": "#b3d4ff",
                "level_warning": "#fff294",
                "level_error": "#ffb3b8",
                "level_critical": "#f0c2f2",
                "timestamp": "#deddda",
                "traceback": "#deddda",
            }
            if include_source_and_tag:
                palette["source"] = "#b3d4ff"
                palette["tag"] = "#deddda"
            return palette
        palette = {
            "level_debug": "#b5b4b0",
            "level_info": "#8abcf5",
            "level_warning": "#f8e45c",
            "level_error": "#ff858c",
            "level_critical": "#e09ae1",
            "timestamp": "#b5b4b0",
            "traceback": "#b5b4b0",
        }
        if include_source_and_tag:
            palette["source"] = "#8abcf5"
            palette["tag"] = "#b5b4b0"
        return palette

    if is_hc:
        palette = {
            "level_debug": "#3d3846",
            "level_info": "#0f4180",
            "level_warning": "#573b00",
            "level_error": "#8c0d16",
            "level_critical": "#541b69",
            "timestamp": "#3d3846",
            "traceback": "#3d3846",
        }
        if include_source_and_tag:
            palette["source"] = "#0f4180"
            palette["tag"] = "#3d3846"
        return palette

    palette = {
        "level_debug": "#5e5c64",
        "level_info": "#1557a8",
        "level_warning": "#785300",
        "level_error": "#b01520",
        "level_critical": "#702c88",
        "timestamp": "#5e5c64",
        "traceback": "#5e5c64",
    }
    if include_source_and_tag:
        palette["source"] = "#1557a8"
        palette["tag"] = "#5e5c64"
    return palette


def apply_log_tag_colors(text_view: Any, palette: dict[str, str]) -> None:
    """Update text tag foreground colors on a Gtk.TextView buffer."""
    tag_table = text_view.get_buffer().get_tag_table()
    for tag_name, color in palette.items():
        tag = tag_table.lookup(tag_name)
        if tag is not None:
            tag.set_property("foreground", color)
