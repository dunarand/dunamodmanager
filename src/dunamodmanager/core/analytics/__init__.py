"""Analytics subsystem package entry point."""

from dunamodmanager.core.analytics.collector import AnalyticsCollector
from dunamodmanager.core.analytics.color_extractor import THEME_PRESETS, PaletteExtractor
from dunamodmanager.core.analytics.models import (
    RGBA,
    AnalyticsCardConfig,
    CardLayoutMode,
    CardTheme,
    CategoryStat,
    ChartExportConfig,
    GameSummaryMetric,
    HistogramBin,
    ModlistAnalyticsReport,
    StorageStats,
    Superlatives,
)
from dunamodmanager.core.analytics.stats import (
    DEFAULT_STAT_KEYS,
    StatDescriptor,
    compute_all_stat_descriptors,
    resolve_stat_descriptors,
)

__all__ = [
    "DEFAULT_STAT_KEYS",
    "RGBA",
    "AnalyticsCardConfig",
    "AnalyticsCollector",
    "CardLayoutMode",
    "CardTheme",
    "CategoryStat",
    "ChartExportConfig",
    "GameSummaryMetric",
    "HistogramBin",
    "ModlistAnalyticsReport",
    "PaletteExtractor",
    "StatDescriptor",
    "StorageStats",
    "Superlatives",
    "THEME_PRESETS",
    "compute_all_stat_descriptors",
    "resolve_stat_descriptors",
]
