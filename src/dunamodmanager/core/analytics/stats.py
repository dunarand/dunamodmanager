"""Statistical metric descriptors and resolution for Mod Analytics."""

from __future__ import annotations

from dataclasses import dataclass

from dunamodmanager.core.analytics.models import GameSummaryMetric, ModlistAnalyticsReport
from dunamodmanager.core.i18n import translate, translate_plural
from dunamodmanager.core.utils.formatting import format_size


@dataclass(frozen=True, slots=True)
class StatDescriptor:
    """A formatted statistical metric rendered onto an analytics card chip."""

    key: str
    label: str
    value: str
    subtitle: str = ""


DEFAULT_STAT_KEYS = ("active_ratio", "favorite_category")
LIBRARY_STAT_KEYS = ("active_ratio", "managed_games", "leading_games")


def leading_games(report: ModlistAnalyticsReport, limit: int = 3) -> list[GameSummaryMetric]:
    """Rank up to `limit` games with an enabled loadout."""
    return sorted(
        (game for game in report.library_summaries if game.enabled_mods > 0),
        key=lambda game: (-game.enabled_mods, game.display_name.casefold(), game.game_id),
    )[:limit]


def compute_all_stat_descriptors(report: ModlistAnalyticsReport) -> dict[str, StatDescriptor]:
    """Calculate and format all supported stat chips from an analytical report."""
    is_library = report.game_domain == "all_games"
    storage = report.storage
    superlatives = report.superlatives
    descriptors: dict[str, StatDescriptor] = {
        "total_mods": StatDescriptor(
            key="total_mods",
            label=translate("ui.analytics.stats.total_mods"),
            value=str(report.total_mods),
        ),
        "active_ratio": StatDescriptor(
            key="active_ratio",
            label=translate("ui.analytics.stats.library_enabled_mods")
            if is_library
            else translate("ui.analytics.stats.active_mods"),
            value=str(report.enabled_mods),
        ),
        "archive_storage": StatDescriptor(
            key="archive_storage",
            label=translate("ui.analytics.stats.archive_storage"),
            value=format_size(storage.total_archive_bytes),
        ),
        "staged_assets": StatDescriptor(
            key="staged_assets",
            label=translate("ui.analytics.stats.staged_assets"),
            value=format_size(storage.staged_bytes),
        ),
        "largest_archive": StatDescriptor(
            key="largest_archive",
            label=translate("ui.analytics.stats.largest_archive"),
            value=format_size(storage.largest_archive_bytes),
        ),
        "hardlink_savings": StatDescriptor(
            key="hardlink_savings",
            label=translate("ui.analytics.stats.hardlink_savings"),
            value=format_size(storage.dedup_saved_bytes),
        ),
        "keystone_mod": StatDescriptor(
            key="keystone_mod",
            label=translate("ui.analytics.stats.keystone_mod"),
            value=superlatives.keystone_mod_name or "",
            subtitle=translate_plural(
                "ui.analytics.card.keystone_dependents", superlatives.keystone_dependent_count
            ),
        ),
        "veteran_mod": StatDescriptor(
            key="veteran_mod",
            label=translate("ui.analytics.stats.veteran_mod"),
            value=superlatives.veteran_mod_name or "",
            subtitle=translate("ui.analytics.stats.oldest_maintained"),
        ),
        "top_creator": StatDescriptor(
            key="top_creator",
            label=translate("ui.analytics.stats.top_creator"),
            value=superlatives.top_creator_name or "",
            subtitle=translate_plural(
                "ui.analytics.stats.creator_mods_count", superlatives.top_creator_mod_count
            ),
        ),
        "disk_devourer": StatDescriptor(
            key="disk_devourer",
            label=translate("ui.analytics.stats.disk_devourer"),
            value=superlatives.largest_mod_name or "",
            subtitle=translate(
                "ui.analytics.stats.disk_devourer_sub",
                size=format_size(superlatives.largest_mod_bytes),
            )
            if superlatives.largest_mod_bytes > 0
            else "",
        ),
    }

    if is_library:
        descriptors["managed_games"] = StatDescriptor(
            "managed_games",
            translate("ui.analytics.stats.managed_games"),
            str(len(report.library_summaries)),
        )
        leaders = leading_games(report)
        if leaders and len(report.library_summaries) > 1:
            descriptors["leading_games"] = StatDescriptor(
                "leading_games",
                translate("ui.analytics.stats.leading_games"),
                leaders[0].display_name,
                translate_plural("ui.analytics.stats.enabled_count", leaders[0].enabled_mods),
            )
    elif report.categories:
        top_category = max(report.categories, key=lambda category: category.mod_count)
        descriptors["favorite_category"] = StatDescriptor(
            "favorite_category",
            translate("ui.analytics.stats.favorite_category"),
            top_category.category_name,
            translate_plural("ui.analytics.stats.category_mods", top_category.mod_count),
        )

    # A zero byte count can also mean the directory could not be measured.
    measurements = {
        "archive_storage": storage.total_archive_bytes,
        "staged_assets": storage.staged_bytes,
        "largest_archive": storage.largest_archive_bytes,
        "hardlink_savings": storage.dedup_saved_bytes,
    }
    return {
        key: descriptor
        for key, descriptor in descriptors.items()
        if descriptor.value and measurements.get(key, 1) > 0
    }


def resolve_stat_descriptors(
    report: ModlistAnalyticsReport,
    max_stats: int = 6,
    user_selected_keys: list[str] | None = None,
) -> list[StatDescriptor]:
    """Resolve ordered stat descriptors for analytics cards with optional user overrides."""
    all_descriptors = compute_all_stat_descriptors(report)

    defaults = LIBRARY_STAT_KEYS if report.game_domain == "all_games" else DEFAULT_STAT_KEYS
    keys = defaults if user_selected_keys is None else dict.fromkeys(user_selected_keys)
    return [all_descriptors[key] for key in keys if key in all_descriptors][:max_stats]
