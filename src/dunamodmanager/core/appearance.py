"""Color palettes for the application interface."""

import math
import re
from dataclasses import dataclass, fields

from dunamodmanager.core.analytics.color_extractor import THEME_PRESETS
from dunamodmanager.core.analytics.models import RGBA

SYSTEM_THEME = "system"
ARTWORK_THEME = "artwork"
BUILTIN_THEMES = {f"builtin:{name}": name for name in THEME_PRESETS}
_HEX_COLOR = re.compile(r"#[0-9a-fA-F]{6}\Z")


def _luminance(color: RGBA) -> float:
    channels = [
        value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4
        for value in color[:3]
    ]
    return math.fsum(weight * value for weight, value in zip((0.2126, 0.7152, 0.0722), channels))


def _contrast(color: str, background: str) -> float:
    low, high = sorted(_luminance(RGBA.from_hex(value)) for value in (color, background))
    return (high + 0.05) / (low + 0.05)


def _blend(base: str, tint: str, amount: float) -> str:
    r, g, b = (
        start + (end - start) * amount
        for start, end in zip(RGBA.from_hex(base)[:3], RGBA.from_hex(tint)[:3])
    )
    return RGBA(r, g, b).to_hex()


@dataclass(frozen=True, slots=True)
class InterfacePalette:
    dark: bool
    window: str
    surface: str
    sidebar: str
    text: str
    accent: str

    COLOR_ROLES = ("window", "surface", "sidebar", "text", "accent")

    @property
    def has_readable_text(self) -> bool:
        return all(_contrast(self.text, color) >= 4.5 for color in self.backgrounds)

    @property
    def backgrounds(self) -> tuple[str, str, str]:
        return self.window, self.surface, self.sidebar

    @property
    def accent_text(self) -> str:
        background = self.accent_background
        return max(("#000000", "#ffffff"), key=lambda color: _contrast(color, background))

    @property
    def accent_background(self) -> str:
        """Keep selected backgrounds distinguishable from the surrounding surface."""
        return self._contrasting_accent(3.0)

    @property
    def accent_foreground(self) -> str:
        # Links and flat actions use the accent on each ordinary surface.
        return self._contrasting_accent(4.5)

    def readable_foreground(self, color: str) -> str:
        """Keep semantic hues legible even when a theme changes the native surfaces."""
        if all(_contrast(color, background) >= 4.5 for background in self.backgrounds):
            return color
        for step in range(1, 11):
            for neutral in ("#000000", "#ffffff"):
                candidate = _blend(color, neutral, step / 10)
                if all(_contrast(candidate, bg) >= 4.5 for bg in self.backgrounds):
                    return candidate
        return self.text

    def _contrasting_accent(self, minimum_ratio: float) -> str:
        candidate = self.accent
        for step in range(1, 11):
            if all(_contrast(candidate, color) >= minimum_ratio for color in self.backgrounds):
                return candidate
            candidate = _blend(self.accent, self.text, step / 10)
        return self.text

    def to_config(self, name: str) -> dict[str, str | bool]:
        return {"name": name, **{field.name: getattr(self, field.name) for field in fields(self)}}

    @classmethod
    def from_config(cls, data: object) -> tuple[str, "InterfacePalette"] | None:
        if not isinstance(data, dict):
            return None
        name, dark = data.get("name"), data.get("dark")
        if not isinstance(name, str) or not name.strip() or not isinstance(dark, bool):
            return None
        colors: dict[str, str] = {}
        for role in cls.COLOR_ROLES:
            color = data.get(role)
            if not isinstance(color, str) or not _HEX_COLOR.fullmatch(color):
                return None
            colors[role] = color.lower()
        palette = cls(
            dark,
            colors["window"],
            colors["surface"],
            colors["sidebar"],
            colors["text"],
            colors["accent"],
        )
        return (name.strip(), palette) if palette.has_readable_text else None


def builtin_palette(name: str) -> InterfacePalette:
    card = THEME_PRESETS[name]
    window, surface = card.bg_gradient[0].to_hex(), card.card_surface.to_hex()
    sidebar = _blend(window, surface, 0.60)
    dark = _contrast("#ffffff", window) > _contrast("#000000", window)
    text = card.text_primary.to_hex()
    backgrounds = (window, surface, sidebar)
    if any(_contrast(text, color) < 4.5 for color in backgrounds):
        text = "#ffffff" if dark else "#000000"
    return InterfacePalette(dark, window, surface, sidebar, text, card.primary_accent.to_hex())


def artwork_palette(accent: str, *, dark: bool) -> InterfacePalette:
    base = builtin_palette("Adwaita Dark" if dark else "Adwaita Light")
    window = _blend(base.window, accent, 0.04)
    surface = _blend(base.surface, accent, 0.06)
    sidebar = _blend(base.sidebar, accent, 0.10)
    return InterfacePalette(dark, window, surface, sidebar, base.text, accent)
