"""Analytics subsystem package entry point with lazy submodule exports."""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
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

_EXPORTS: dict[str, tuple[str, str]] = {
    "AnalyticsCollector": ("dunamodmanager.core.analytics.collector", "AnalyticsCollector"),
    "PaletteExtractor": ("dunamodmanager.core.analytics.color_extractor", "PaletteExtractor"),
    "THEME_PRESETS": ("dunamodmanager.core.analytics.color_extractor", "THEME_PRESETS"),
    "RGBA": ("dunamodmanager.core.analytics.models", "RGBA"),
    "AnalyticsCardConfig": ("dunamodmanager.core.analytics.models", "AnalyticsCardConfig"),
    "CardLayoutMode": ("dunamodmanager.core.analytics.models", "CardLayoutMode"),
    "CardTheme": ("dunamodmanager.core.analytics.models", "CardTheme"),
    "CategoryStat": ("dunamodmanager.core.analytics.models", "CategoryStat"),
    "ChartExportConfig": ("dunamodmanager.core.analytics.models", "ChartExportConfig"),
    "GameSummaryMetric": ("dunamodmanager.core.analytics.models", "GameSummaryMetric"),
    "HistogramBin": ("dunamodmanager.core.analytics.models", "HistogramBin"),
    "ModlistAnalyticsReport": ("dunamodmanager.core.analytics.models", "ModlistAnalyticsReport"),
    "StorageStats": ("dunamodmanager.core.analytics.models", "StorageStats"),
    "Superlatives": ("dunamodmanager.core.analytics.models", "Superlatives"),
    "DEFAULT_STAT_KEYS": ("dunamodmanager.core.analytics.stats", "DEFAULT_STAT_KEYS"),
    "StatDescriptor": ("dunamodmanager.core.analytics.stats", "StatDescriptor"),
    "compute_all_stat_descriptors": (
        "dunamodmanager.core.analytics.stats",
        "compute_all_stat_descriptors",
    ),
    "resolve_stat_descriptors": (
        "dunamodmanager.core.analytics.stats",
        "resolve_stat_descriptors",
    ),
}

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


def __getattr__(name: str) -> Any:
    target = _EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attr_name = target
    value = getattr(import_module(module_name), attr_name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted({*globals(), *__all__})
