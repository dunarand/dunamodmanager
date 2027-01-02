"""GdkPixbuf pixel downsampling, median-cut palette extraction, and WCAG contrast science."""

from __future__ import annotations

import colorsys
import logging
from typing import TYPE_CHECKING

from dunamodmanager.core.analytics.models import RGBA, CardTheme

if TYPE_CHECKING:
    from gi.repository import GdkPixbuf

logger = logging.getLogger(__name__)


def _median_cut_box(pixels: list[tuple[int, int, int]], depth: int) -> list[tuple[int, int, int]]:
    """Recursively split color box along largest channel span to extract representative palette."""
    if not pixels:
        return []
    if depth <= 0 or len(pixels) <= 1:
        # Calculate centroid average of box
        r_avg = sum(p[0] for p in pixels) // len(pixels)
        g_avg = sum(p[1] for p in pixels) // len(pixels)
        b_avg = sum(p[2] for p in pixels) // len(pixels)
        return [(r_avg, g_avg, b_avg)]

    r_min = min(p[0] for p in pixels)
    r_max = max(p[0] for p in pixels)
    g_min = min(p[1] for p in pixels)
    g_max = max(p[1] for p in pixels)
    b_min = min(p[2] for p in pixels)
    b_max = max(p[2] for p in pixels)

    r_range = r_max - r_min
    g_range = g_max - g_min
    b_range = b_max - b_min

    # Sort pixels along channel with greatest variation
    if r_range >= g_range and r_range >= b_range:
        pixels.sort(key=lambda p: p[0])
    elif g_range >= r_range and g_range >= b_range:
        pixels.sort(key=lambda p: p[1])
    else:
        pixels.sort(key=lambda p: p[2])

    median_idx = len(pixels) // 2
    return _median_cut_box(pixels[:median_idx], depth - 1) + _median_cut_box(
        pixels[median_idx:], depth - 1
    )


class PaletteExtractor:
    """Extracts harmonious card themes from game artwork banners using GdkPixbuf and median-cut."""

    @staticmethod
    def extract_from_pixbuf(pixbuf: GdkPixbuf.Pixbuf, target_colors: int = 8) -> list[RGBA]:
        """
        Extract dominant colors directly from a GdkPixbuf downsampled to 96x96
        for speed and fidelity.
        """
        width = pixbuf.get_width()
        height = pixbuf.get_height()
        if width > 96 or height > 96:
            from dunamodmanager.core.image_normalizer import load_gdk_pixbuf

            gdk_pixbuf = load_gdk_pixbuf()
            scaled = pixbuf.scale_simple(96, 96, gdk_pixbuf.InterpType.BILINEAR)
            if scaled:
                pixbuf = scaled
                width = 96
                height = 96

        n_channels = pixbuf.get_n_channels()
        rowstride = pixbuf.get_rowstride()
        pixels_bytes = pixbuf.get_pixels()

        samples: list[tuple[int, int, int]] = []
        visible_pixels: list[tuple[int, int, int]] = []
        has_alpha = pixbuf.get_has_alpha()
        for y in range(height):
            row_offset = y * rowstride
            for x in range(width):
                px_offset = row_offset + x * n_channels
                if has_alpha and pixels_bytes[px_offset + 3] == 0:
                    continue
                r = pixels_bytes[px_offset]
                g = pixels_bytes[px_offset + 1]
                b = pixels_bytes[px_offset + 2]
                pixel = (r, g, b)
                visible_pixels.append(pixel)
                # Filter out pure blacks and blown-out whites for better saturation
                lum = 0.2126 * (r / 255.0) + 0.7152 * (g / 255.0) + 0.0722 * (b / 255.0)
                if 0.05 < lum < 0.95:
                    samples.append(pixel)

        depth = 5 if target_colors >= 8 else 3
        quantized = _median_cut_box(samples or visible_pixels, depth)
        return [RGBA(r / 255.0, g / 255.0, b / 255.0) for r, g, b in quantized]

    @classmethod
    def generate_theme_from_palette(
        cls, palette: list[RGBA], name: str = "Artwork Derived"
    ) -> CardTheme:
        """Derive complete CardTheme from extracted palette with WCAG contrast enforcement."""
        if not palette:
            return CardTheme(
                name="Default Dark",
                bg_gradient=(RGBA(0.08, 0.09, 0.11), RGBA(0.04, 0.05, 0.06)),
                card_surface=RGBA(0.12, 0.13, 0.16, 0.92),
                primary_accent=RGBA(0.2, 0.55, 0.95),
                secondary_accent=RGBA(0.35, 0.8, 0.6),
                text_primary=RGBA(0.96, 0.96, 0.98),
                text_muted=RGBA(0.65, 0.67, 0.72),
            )

        # Score by chroma, saturation, and brightness without penalizing bright vivid hues
        def _vibrancy(c: RGBA) -> float:
            mx = max(c.r, c.g, c.b)
            mn = min(c.r, c.g, c.b)
            chroma = mx - mn
            sat = chroma / mx if mx > 0 else 0.0
            _, _, val = colorsys.rgb_to_hsv(c.r, c.g, c.b)
            if val < 0.25 or sat < 0.20:
                return sat * val * 0.1
            return (sat**1.2) * (val**0.8) * (1.0 + chroma)

        sorted_palette = sorted(palette, key=_vibrancy, reverse=True)

        def _boost_accent_vibrancy(
            c: RGBA, sat_multiplier: float = 1.35, min_sat: float = 0.45
        ) -> RGBA:
            """Boost chroma and ensure accents pop vibrantly on dark canvas surfaces."""
            mx = max(c.r, c.g, c.b)
            mn = min(c.r, c.g, c.b)
            orig_sat = (mx - mn) / mx if mx > 0 else 0.0
            if orig_sat < 0.08:
                # Retain neutral gray tone while guaranteeing legibility against card surfaces
                lum = min(0.92, max(0.48, c.luminance))
                return RGBA(lum, lum, lum, c.a)
            hue, lightness, saturation = colorsys.rgb_to_hls(c.r, c.g, c.b)
            saturation = min(1.0, max(min_sat, saturation * sat_multiplier))
            lightness = min(0.82, max(0.48, lightness))
            r, g, b = colorsys.hls_to_rgb(hue, lightness, saturation)
            return RGBA(r, g, b, c.a)

        primary_candidate = sorted_palette[0]
        p_h, _, _ = colorsys.rgb_to_hsv(
            primary_candidate.r, primary_candidate.g, primary_candidate.b
        )

        secondary_candidate = sorted_palette[1] if len(sorted_palette) > 1 else primary_candidate
        for cand in sorted_palette[1:]:
            cand_h, _, _ = colorsys.rgb_to_hsv(cand.r, cand.g, cand.b)
            hue_diff = min(abs(cand_h - p_h), 1.0 - abs(cand_h - p_h))
            if hue_diff >= 0.12 and _vibrancy(cand) > 0.15:
                secondary_candidate = cand
                break

        primary = _boost_accent_vibrancy(primary_candidate)
        secondary = (
            _boost_accent_vibrancy(secondary_candidate, sat_multiplier=1.25, min_sat=0.40)
            if secondary_candidate != primary_candidate
            else primary
        )

        # Surface & background tints derived from darkest toned colors
        darkest = min(palette, key=lambda c: c.luminance)
        bg_start = RGBA(
            max(0.03, darkest.r * 0.25), max(0.03, darkest.g * 0.25), max(0.04, darkest.b * 0.25)
        )
        bg_end = RGBA(
            max(0.01, darkest.r * 0.12), max(0.01, darkest.g * 0.12), max(0.02, darkest.b * 0.12)
        )
        surface = RGBA(
            max(0.06, darkest.r * 0.4),
            max(0.06, darkest.g * 0.4),
            max(0.08, darkest.b * 0.4),
            0.92,
        )

        # WCAG text contrast check
        white = RGBA(0.96, 0.96, 0.98)
        black = RGBA(0.08, 0.08, 0.1)
        text_primary = white if surface.contrast_ratio(white) >= 4.5 else black
        text_muted = RGBA(0.65, 0.67, 0.72) if text_primary == white else RGBA(0.35, 0.35, 0.38)

        return CardTheme(
            name=name,
            bg_gradient=(bg_start, bg_end),
            card_surface=surface,
            primary_accent=primary,
            secondary_accent=secondary,
            text_primary=text_primary,
            text_muted=text_muted,
        )


# Canonical Theme Presets
THEME_PRESETS: dict[str, CardTheme] = {
    "Adwaita Dark": CardTheme(
        name="Adwaita Dark",
        bg_gradient=(RGBA(0.12, 0.12, 0.14), RGBA(0.07, 0.07, 0.08)),
        card_surface=RGBA(0.15, 0.15, 0.18, 0.95),
        primary_accent=RGBA(0.21, 0.52, 0.89),
        secondary_accent=RGBA(0.18, 0.75, 0.64),
        text_primary=RGBA(0.96, 0.96, 0.98),
        text_muted=RGBA(0.68, 0.70, 0.75),
    ),
    "Adwaita Light": CardTheme(
        name="Adwaita Light",
        bg_gradient=(RGBA(0.98, 0.98, 0.98), RGBA(0.92, 0.92, 0.94)),
        card_surface=RGBA(1.00, 1.00, 1.00, 0.96),
        primary_accent=RGBA(0.21, 0.52, 0.89),
        secondary_accent=RGBA(0.15, 0.64, 0.41),
        text_primary=RGBA(0.12, 0.12, 0.14),
        text_muted=RGBA(0.37, 0.36, 0.39),
    ),
    "Catppuccin Mocha": CardTheme(
        name="Catppuccin Mocha",
        bg_gradient=(RGBA(0.12, 0.12, 0.18), RGBA(0.07, 0.07, 0.11)),
        card_surface=RGBA(0.19, 0.20, 0.27, 0.95),
        primary_accent=RGBA(0.79, 0.65, 0.97),
        secondary_accent=RGBA(0.54, 0.83, 0.99),
        text_primary=RGBA(0.80, 0.84, 0.96),
        text_muted=RGBA(0.65, 0.69, 0.82),
    ),
    "Catppuccin Latte": CardTheme(
        name="Catppuccin Latte",
        bg_gradient=(RGBA(0.94, 0.95, 0.96), RGBA(0.90, 0.91, 0.94)),
        card_surface=RGBA(1.00, 1.00, 1.00, 0.96),
        primary_accent=RGBA(0.53, 0.22, 0.94),
        secondary_accent=RGBA(0.12, 0.40, 0.96),
        text_primary=RGBA(0.30, 0.31, 0.41),
        text_muted=RGBA(0.42, 0.44, 0.52),
    ),
    "Dracula": CardTheme(
        name="Dracula",
        bg_gradient=(RGBA(0.16, 0.16, 0.21), RGBA(0.12, 0.12, 0.16)),
        card_surface=RGBA(0.20, 0.22, 0.27, 0.95),
        primary_accent=RGBA(0.74, 0.58, 0.98),
        secondary_accent=RGBA(1.00, 0.47, 0.78),
        text_primary=RGBA(0.97, 0.97, 0.95),
        text_muted=RGBA(0.55, 0.61, 0.79),
    ),
    "Everforest Dark": CardTheme(
        name="Everforest Dark",
        bg_gradient=(RGBA(0.18, 0.21, 0.23), RGBA(0.14, 0.16, 0.18)),
        card_surface=RGBA(0.20, 0.25, 0.27, 0.95),
        primary_accent=RGBA(0.65, 0.75, 0.50),
        secondary_accent=RGBA(0.51, 0.75, 0.57),
        text_primary=RGBA(0.83, 0.78, 0.67),
        text_muted=RGBA(0.56, 0.61, 0.57),
    ),
    "Gruvbox Dark": CardTheme(
        name="Gruvbox Dark",
        bg_gradient=(RGBA(0.16, 0.16, 0.16), RGBA(0.11, 0.11, 0.11)),
        card_surface=RGBA(0.20, 0.20, 0.20, 0.95),
        primary_accent=RGBA(0.99, 0.50, 0.10),
        secondary_accent=RGBA(0.72, 0.73, 0.15),
        text_primary=RGBA(0.92, 0.86, 0.70),
        text_muted=RGBA(0.66, 0.60, 0.52),
    ),
    "Kanagawa": CardTheme(
        name="Kanagawa",
        bg_gradient=(RGBA(0.12, 0.12, 0.16), RGBA(0.09, 0.09, 0.11)),
        card_surface=RGBA(0.16, 0.16, 0.22, 0.95),
        primary_accent=RGBA(0.49, 0.61, 0.85),
        secondary_accent=RGBA(0.58, 0.50, 0.72),
        text_primary=RGBA(0.86, 0.84, 0.73),
        text_muted=RGBA(0.60, 0.60, 0.56),
    ),
    "Nord": CardTheme(
        name="Nord",
        bg_gradient=(RGBA(0.18, 0.20, 0.25), RGBA(0.12, 0.14, 0.18)),
        card_surface=RGBA(0.23, 0.26, 0.32, 0.95),
        primary_accent=RGBA(0.53, 0.75, 0.82),
        secondary_accent=RGBA(0.64, 0.75, 0.55),
        text_primary=RGBA(0.93, 0.94, 0.96),
        text_muted=RGBA(0.85, 0.87, 0.91),
    ),
    "One Dark": CardTheme(
        name="One Dark",
        bg_gradient=(RGBA(0.16, 0.17, 0.20), RGBA(0.12, 0.13, 0.15)),
        card_surface=RGBA(0.18, 0.20, 0.25, 0.95),
        primary_accent=RGBA(0.38, 0.69, 0.94),
        secondary_accent=RGBA(0.60, 0.76, 0.47),
        text_primary=RGBA(0.84, 0.85, 0.88),
        text_muted=RGBA(0.55, 0.58, 0.64),
    ),
    "Rosé Pine": CardTheme(
        name="Rosé Pine",
        bg_gradient=(RGBA(0.10, 0.09, 0.14), RGBA(0.07, 0.06, 0.10)),
        card_surface=RGBA(0.15, 0.14, 0.23, 0.95),
        primary_accent=RGBA(0.92, 0.74, 0.73),
        secondary_accent=RGBA(0.77, 0.65, 0.91),
        text_primary=RGBA(0.88, 0.87, 0.96),
        text_muted=RGBA(0.56, 0.55, 0.67),
    ),
    "Solarized Dark": CardTheme(
        name="Solarized Dark",
        bg_gradient=(RGBA(0.00, 0.17, 0.21), RGBA(0.00, 0.12, 0.15)),
        card_surface=RGBA(0.03, 0.21, 0.26, 0.95),
        primary_accent=RGBA(0.15, 0.55, 0.82),
        secondary_accent=RGBA(0.16, 0.63, 0.60),
        text_primary=RGBA(0.93, 0.91, 0.84),
        text_muted=RGBA(0.58, 0.63, 0.63),
    ),
    "Solarized Light": CardTheme(
        name="Solarized Light",
        bg_gradient=(RGBA(0.99, 0.96, 0.89), RGBA(0.93, 0.91, 0.84)),
        card_surface=RGBA(1.00, 0.99, 0.96, 0.96),
        primary_accent=RGBA(0.15, 0.55, 0.82),
        secondary_accent=RGBA(0.16, 0.63, 0.60),
        text_primary=RGBA(0.03, 0.21, 0.26),
        text_muted=RGBA(0.35, 0.43, 0.46),
    ),
    "Tokyo Night": CardTheme(
        name="Tokyo Night",
        bg_gradient=(RGBA(0.10, 0.11, 0.18), RGBA(0.05, 0.06, 0.10)),
        card_surface=RGBA(0.15, 0.16, 0.24, 0.95),
        primary_accent=RGBA(0.48, 0.67, 0.98),
        secondary_accent=RGBA(0.98, 0.44, 0.52),
        text_primary=RGBA(0.75, 0.79, 0.93),
        text_muted=RGBA(0.55, 0.59, 0.74),
    ),
    "Cyberpunk Neon": CardTheme(
        name="Cyberpunk Neon",
        bg_gradient=(RGBA(0.08, 0.02, 0.12), RGBA(0.02, 0.01, 0.05)),
        card_surface=RGBA(0.12, 0.05, 0.18, 0.95),
        primary_accent=RGBA(0.99, 0.92, 0.0),
        secondary_accent=RGBA(0.0, 0.95, 0.95),
        text_primary=RGBA(0.98, 0.98, 1.0),
        text_muted=RGBA(0.75, 0.70, 0.85),
    ),
}
