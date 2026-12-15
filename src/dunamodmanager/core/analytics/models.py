"""Data models and type definitions for Mod Analytics."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import NamedTuple

from dunamodmanager.core.models.enums import ModSourceType


class RGBA(NamedTuple):
    """Normalized red, green, blue, alpha color tuple (0.0 to 1.0)."""

    r: float
    g: float
    b: float
    a: float = 1.0

    @classmethod
    def from_hex(cls, hex_str: str, alpha: float = 1.0) -> RGBA:
        """Parse #RGB, #RRGGBB, or #RRGGBBAA hex color string."""
        s = hex_str.lstrip("#")
        if len(s) == 3:
            s = "".join(c * 2 for c in s)
        if len(s) == 6:
            r = int(s[0:2], 16) / 255.0
            g = int(s[2:4], 16) / 255.0
            b = int(s[4:6], 16) / 255.0
            return cls(r, g, b, alpha)
        if len(s) == 8:
            r = int(s[0:2], 16) / 255.0
            g = int(s[2:4], 16) / 255.0
            b = int(s[4:6], 16) / 255.0
            a = int(s[6:8], 16) / 255.0
            return cls(r, g, b, a)
        return cls(0.0, 0.0, 0.0, alpha)

    def to_hex(self, include_alpha: bool = False) -> str:
        """Serialize color to #RRGGBB or #RRGGBBAA."""
        ir = int(round(self.r * 255))
        ig = int(round(self.g * 255))
        ib = int(round(self.b * 255))
        if include_alpha:
            ia = int(round(self.a * 255))
            return f"#{ir:02x}{ig:02x}{ib:02x}{ia:02x}"
        return f"#{ir:02x}{ig:02x}{ib:02x}"

    @property
    def luminance(self) -> float:
        """WCAG 2.1 relative luminance."""
        return 0.2126 * self.r + 0.7152 * self.g + 0.0722 * self.b

    def contrast_ratio(self, other: RGBA) -> float:
        """Calculate WCAG contrast ratio against another RGBA color."""
        l1 = max(self.luminance, other.luminance)
        l2 = min(self.luminance, other.luminance)
        return (l1 + 0.05) / (l2 + 0.05)


class CardLayoutMode(StrEnum):
    """Layout geometry modes for social export cards."""

    POSTER = "poster"  # 16:9 widescreen hero (1200x675 / 1200x630)
    SPEC_SHEET = "spec_sheet"  # Data-dense 3-column technical layout
    MINI_BADGE = "mini_badge"  # 1:1 square trading card (1080x1080)


@dataclass(slots=True)
class CardTheme:
    """Styling theme for analytics card composition."""

    name: str
    bg_gradient: tuple[RGBA, RGBA]
    card_surface: RGBA
    primary_accent: RGBA
    secondary_accent: RGBA
    text_primary: RGBA
    text_muted: RGBA
    font_family: str = "Sans"


@dataclass(slots=True)
class CategoryStat:
    """Aggregated mod count and activity per category."""

    category_name: str
    mod_count: int
    active_files: int
    percentage: float = 0.0


@dataclass(slots=True)
class HistogramBin:
    """Frequency bin for mod archive/file counts."""

    bin_name: str
    sort_order: int
    frequency: int


@dataclass(slots=True)
class StorageStats:
    """Storage footprint and deduplication efficiency metrics."""

    total_archive_bytes: int = 0
    total_archives: int = 0
    largest_archive_bytes: int = 0
    staged_bytes: int = 0
    dedup_saved_bytes: int = 0


@dataclass(slots=True)
class Superlatives:
    """Noteworthy outliers and quirks in the modlist."""

    keystone_mod_uid: str | None = None
    keystone_mod_name: str | None = None
    keystone_dependent_count: int = 0

    veteran_mod_uid: str | None = None
    veteran_mod_name: str | None = None
    veteran_updated_timestamp: int = 0

    top_creator_name: str | None = None
    top_creator_mod_count: int = 0

    largest_mod_name: str | None = None
    largest_mod_bytes: int = 0


@dataclass(slots=True)
class GameSummaryMetric:
    """Cross-game summary metrics for multi-game library comparisons."""

    game_id: str
    display_name: str
    total_mods: int
    enabled_mods: int
    disabled_mods: int
    archive_bytes: int
    staged_bytes: int
    total_disk_bytes: int
    average_mod_bytes: int


@dataclass(slots=True)
class LeaderboardEntry:
    """Individual ranked entry in an outlier leaderboard."""

    rank: int
    mod_uid: str
    mod_name: str
    metric_value: int | float
    formatted_value: str
    game_name: str | None = None


@dataclass(slots=True)
class FileTypeDistribution:
    """Breakdown of deployed game files by file extension/category."""

    extension: str
    file_count: int
    percentage: float = 0.0


@dataclass(slots=True)
class ModSourceStat:
    """Installed mod count and percentage composition per origin source."""

    source_type: ModSourceType
    display_name: str
    mod_count: int
    percentage: float = 0.0


@dataclass(slots=True)
class OutlierLeaderboards:
    """Top 10 deep metric outlier leaderboards."""

    top_disk_footprint: list[LeaderboardEntry] = field(default_factory=list)
    top_deployed_files: list[LeaderboardEntry] = field(default_factory=list)
    top_dependencies: list[LeaderboardEntry] = field(default_factory=list)
    top_depended_upon: list[LeaderboardEntry] = field(default_factory=list)
    top_creators: list[LeaderboardEntry] = field(default_factory=list)
    oldest_mods: list[LeaderboardEntry] = field(default_factory=list)


@dataclass(slots=True)
class ModlistAnalyticsReport:
    """Full aggregated analytics report for a specific game domain or entire library."""

    game_domain: str
    game_display_name: str
    total_mods: int
    enabled_mods: int
    disabled_mods: int
    categories: list[CategoryStat] = field(default_factory=list)
    file_bins: list[HistogramBin] = field(default_factory=list)
    storage: StorageStats = field(default_factory=StorageStats)
    superlatives: Superlatives = field(default_factory=Superlatives)
    library_summaries: list[GameSummaryMetric] = field(default_factory=list)
    timeline_bins: list[HistogramBin] = field(default_factory=list)
    raw_file_counts: list[int] = field(default_factory=list)
    leaderboards: OutlierLeaderboards = field(default_factory=OutlierLeaderboards)
    file_types: list[FileTypeDistribution] = field(default_factory=list)
    source_composition: list[ModSourceStat] = field(default_factory=list)


@dataclass(slots=True)
class AnalyticsCardConfig:
    """User-customizable configuration for analytics card rendering."""

    layout_mode: CardLayoutMode = CardLayoutMode.POSTER
    theme: CardTheme = field(
        default_factory=lambda: CardTheme(
            name="Default Dark",
            bg_gradient=(RGBA(0.08, 0.09, 0.11), RGBA(0.04, 0.05, 0.06)),
            card_surface=RGBA(0.12, 0.13, 0.16, 0.9),
            primary_accent=RGBA(0.2, 0.55, 0.95),
            secondary_accent=RGBA(0.35, 0.8, 0.6),
            text_primary=RGBA(0.96, 0.96, 0.98),
            text_muted=RGBA(0.65, 0.67, 0.72),
            font_family="Sans",
        )
    )
    selected_stat_keys: list[str] | None = None  # None uses defaults; [] hides every stat.
    username: str = ""
    show_username: bool = True
    show_watermark: bool = True
    text_shadow: bool = False
    artwork_offset_x: float = 0.0
    artwork_offset_y: float = 0.0
    artwork_scale: float = 1.0
    show_game_title: bool = True
    title_position: str = "bottom_left"
    title_size: str = "medium"
    export_format: str = "png"  # "png" | "svg"
    export_scale: int = 1  # 1 | 2 (applies to PNG export & clipboard)


@dataclass(slots=True)
class ChartExportConfig:
    """User-customizable typography, chrome, and export settings for technical charts."""

    show_title: bool = True
    title_size: str = "medium"  # "small" | "medium" | "large"
    title_font_family: str = "Sans"
    show_subtitle: bool = True
    body_font_family: str = "Sans"
    show_username: bool = True
    username: str = ""
    show_watermark: bool = True
    export_format: str = "png"  # "png" | "svg"
    export_scale: int = 2  # 1 | 2 (applies to PNG export & clipboard)
    transparent_background: bool = False
