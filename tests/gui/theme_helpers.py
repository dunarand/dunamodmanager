"""Shared WCAG color contrast helpers for GUI theme and widget tests."""

from __future__ import annotations


def srgb_to_linear(channel: float) -> float:
    return channel / 12.92 if channel <= 0.04045 else ((channel + 0.055) / 1.055) ** 2.4


def hex_to_rgb(hex_color: str) -> tuple[float, float, float]:
    cleaned = hex_color.lstrip("#")
    return (
        int(cleaned[0:2], 16) / 255.0,
        int(cleaned[2:4], 16) / 255.0,
        int(cleaned[4:6], 16) / 255.0,
    )


def relative_luminance(rgb: tuple[float, float, float]) -> float:
    r, g, b = (srgb_to_linear(c) for c in rgb)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def wcag_contrast(fg_rgb: tuple[float, float, float], bg_rgb: tuple[float, float, float]) -> float:
    l1 = relative_luminance(fg_rgb)
    l2 = relative_luminance(bg_rgb)
    lighter, darker = max(l1, l2), min(l1, l2)
    return (lighter + 0.05) / (darker + 0.05)


def composite_alpha(fg_hex: str, alpha: float, base_hex: str) -> tuple[float, float, float]:
    fr, fg, fb = hex_to_rgb(fg_hex)
    br, bg, bb = hex_to_rgb(base_hex)
    return (
        fr * alpha + br * (1.0 - alpha),
        fg * alpha + bg * (1.0 - alpha),
        fb * alpha + bb * (1.0 - alpha),
    )
