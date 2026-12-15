"""Predicate matching logic for library mods in FilterPanel."""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Iterable
from typing import Any, Literal

from dunamodmanager.core.models import ModSourceType
from dunamodmanager.core.troubleshooting.constants import TS_FILTER_MAPPING

logger = logging.getLogger(__name__)


def has_user_tags(item: Any) -> bool:
    """Automatic system/internal tags do not count as user organization."""
    return any(
        isinstance(tag, dict)
        and bool(tag.get("name") or tag.get("tag_id"))
        and not tag.get("is_system")
        and not tag.get("is_internal")
        and not str(tag.get("tag_id", "")).startswith("system_")
        for tag in (getattr(item, "user_tags", None) or [])
    )


def _match_sources(panel: Any, item: Any) -> bool:
    source = getattr(item, "source", ModSourceType.OFFSITE)
    active = getattr(panel, "active_source_filters", set())
    excluded = getattr(panel, "excluded_source_filters", set())
    return source not in excluded and (not active or source in active)


def _match_dependencies(panel: Any, item: Any) -> bool:
    item_id = str(getattr(item, "mod_uid", "") or "")
    has_dependents = item_id in getattr(panel, "_cached_has_dependents_ids", set())
    if getattr(panel, "exclude_has_dependents", False) and has_dependents:
        return False
    if item_id in getattr(panel, "_cached_excluded_dependent_mod_uids", set()):
        return False

    active_deps = getattr(panel, "active_dependency_filters", set())
    include_has_dependents = getattr(panel, "filter_has_dependents", False)
    if not (active_deps or include_has_dependents):
        return True
    return bool(
        (include_has_dependents and has_dependents)
        or (active_deps and item_id in getattr(panel, "_cached_active_dependent_mod_uids", set()))
    )


def _match_hidden_tags(panel: Any, item: Any) -> bool:
    hidden_tag_names = {
        str(t.get("name"))
        for t in getattr(item, "user_tags", [])
        if isinstance(t, dict)
        and (bool(t.get("is_hidden")) or str(t.get("is_hidden")) in ("1", "True", "true"))
    }
    if hidden_tag_names:
        active_tags = getattr(panel, "active_tag_filters", set())
        show_hidden = getattr(panel, "show_hidden_tags", False)
        if not show_hidden and not (active_tags & hidden_tag_names):
            return False
    return True


def _match_status(panel: Any, item: Any) -> bool:
    from dunamodmanager.core.models.enums import ModStatus

    excluded_status = getattr(panel, "excluded_status_filters", set())
    if excluded_status:
        if ModStatus.NEEDS_REPAIR in excluded_status and getattr(item, "needs_repair", False):
            return False
        item_status = getattr(item, "active_status", None) or ModStatus.DOWNLOADED
        if item_status in excluded_status:
            return False

    active_status = getattr(panel, "active_status_filters", set())
    if active_status:
        status_match = False
        if ModStatus.NEEDS_REPAIR in active_status and getattr(item, "needs_repair", False):
            status_match = True
        else:
            item_status = getattr(item, "active_status", None) or ModStatus.DOWNLOADED
            if item_status in active_status:
                status_match = True
        if not status_match:
            return False
    return True


def _match_categories_and_authors(panel: Any, item: Any) -> bool:
    excluded_cats = getattr(panel, "excluded_category_filters", set())
    if excluded_cats and getattr(item, "categories", "") in excluded_cats:
        return False

    active_cats = getattr(panel, "active_category_filters", set())
    if active_cats and getattr(item, "categories", "") not in active_cats:
        return False

    excluded_authors = getattr(panel, "excluded_author_filters", set())
    if excluded_authors and getattr(item, "author", "") in excluded_authors:
        return False

    active_authors = getattr(panel, "active_author_filters", set())
    if active_authors and getattr(item, "author", "") not in active_authors:
        return False

    return True


def _match_tags(panel: Any, item: Any) -> bool:
    excluded_tags = getattr(panel, "excluded_tag_filters", set())
    active_tags = getattr(panel, "active_tag_filters", set())
    mod_tags: set[str] | None = None
    if excluded_tags or active_tags:
        mod_tags = {
            str(t.get("name")) for t in getattr(item, "user_tags", []) if isinstance(t, dict)
        }

    if excluded_tags and mod_tags is not None:
        if excluded_tags & mod_tags:
            return False

    untagged = not has_user_tags(item)
    if getattr(panel, "exclude_untagged", False) and untagged:
        return False
    include_untagged = getattr(panel, "filter_untagged", False)
    if active_tags or include_untagged:
        if not (
            (active_tags and mod_tags and active_tags & mod_tags) or (include_untagged and untagged)
        ):
            return False
    return True


def _match_troubleshooting(panel: Any, item: Any) -> bool:
    excluded_ts = getattr(panel, "excluded_troubleshooting_filters", set())
    active_ts = getattr(panel, "active_troubleshooting_filters", set())
    if excluded_ts or active_ts:
        tags = getattr(item, "user_tags", []) or []
        mod_tag_keys = {str(t.get("tag_id", "")) for t in tags if isinstance(t, dict)} | {
            str(t.get("name", "")) for t in tags if isinstance(t, dict)
        }
        if excluded_ts:
            excluded_target_tags = {
                TS_FILTER_MAPPING[label] for label in excluded_ts if label in TS_FILTER_MAPPING
            }
            if excluded_target_tags & mod_tag_keys:
                return False
        if active_ts:
            active_target_tags = {
                TS_FILTER_MAPPING[label] for label in active_ts if label in TS_FILTER_MAPPING
            }
            if not (active_target_tags & mod_tag_keys):
                return False

    return True


def _match_properties(panel: Any, item: Any) -> bool:
    item_id = str(getattr(item, "mod_uid", ""))
    groups = (
        (
            ("multiple_versions", len(getattr(item, "files", [])) > 1),
            ("can_be_updated", bool(getattr(item, "is_outdated", False))),
        ),
        (
            ("needs_repair", bool(getattr(item, "needs_repair", False))),
            ("unsatisfied_deps", item_id in getattr(panel, "_cached_unsatisfied_ids", set())),
        ),
        (
            ("core_mods", item_id in getattr(panel, "_cached_core_ids", set())),
            ("utility_mods", item_id in getattr(panel, "_cached_utility_ids", set())),
        ),
    )
    for group in groups:
        if any(getattr(panel, f"exclude_{name}", False) and matches for name, matches in group):
            return False
        included = [matches for name, matches in group if getattr(panel, f"filter_{name}", False)]
        if included and not any(included):
            return False
    return True


def _match_search_query(panel: Any, item: Any) -> bool:
    window = getattr(panel, "window", None)
    search_query = ""
    if window:
        raw_sq = getattr(window, "_search_query", None)
        if isinstance(raw_sq, str):
            search_query = raw_sq
        elif hasattr(window, "search_entry") and window.search_entry:
            try:
                txt = window.search_entry.get_text()
                if isinstance(txt, str):
                    search_query = txt.lower().strip()
                    window._search_query = search_query
            except Exception as e:
                logger.debug("Failed to read search entry text: %s", e)
    elif panel:
        raw_sq = getattr(panel, "_search_query", "")
        if isinstance(raw_sq, str):
            search_query = raw_sq

    if search_query:
        search_idx = getattr(item, "search_index", None)
        if search_idx is not None:
            if search_query not in search_idx:
                return False
        else:
            title = getattr(item, "title", "").lower()
            author = getattr(item, "author", "").lower()
            file_name = getattr(item, "active_file_name", "").lower()
            categories = getattr(item, "categories", "").lower()
            if not (
                search_query in title
                or search_query in author
                or search_query in file_name
                or search_query in categories
            ):
                return False

    return True


def _match_sql_query(panel: Any, item: Any) -> bool:
    sql_ids = getattr(panel, "sql_matched_ids", None)
    if sql_ids is None:
        return True
    mod_uid = getattr(item, "id", None) or getattr(item, "mod_uid", None)
    return str(mod_uid) in sql_ids


def match_mod(
    panel: Any,
    list_item: Any,
    *,
    ignore_group: Literal["sources", "dependencies", "tags"] | None = None,
) -> bool:
    """Filter function combining text search and advanced facet filters.

    Evaluates category, author, status, user tag, property, mod tier (core /
    utility / framework), and text search constraints against a mod list item.

    Args:
        panel: FilterPanel instance or mock state carrying active filter sets.
        list_item: A ModItem or Gtk.ListItem wrapping a ModItem.
        ignore_group: Omit this facet's selections when calculating its contextual counts.

    Returns:
        True if the mod passes all active facet filters and search queries.
    """
    item = list_item.get_item() if hasattr(list_item, "get_item") else list_item

    if not _match_search_query(panel, item):
        return False

    has_active_fn = getattr(panel, "has_active_filters", None)
    if has_active_fn is not None:
        has_active = has_active_fn() if callable(has_active_fn) else bool(has_active_fn)
        if not has_active:
            if getattr(item, "user_tags", None):
                return _match_hidden_tags(panel, item)
            return True

    return (
        _match_status(panel, item)
        and _match_categories_and_authors(panel, item)
        and (ignore_group == "sources" or _match_sources(panel, item))
        and (ignore_group == "tags" or _match_tags(panel, item))
        and _match_troubleshooting(panel, item)
        and _match_properties(panel, item)
        and (ignore_group == "dependencies" or _match_dependencies(panel, item))
        and _match_hidden_tags(panel, item)
        and _match_sql_query(panel, item)
    )


def contextual_counts(panel: Any, items: Iterable[Any]) -> Counter[tuple[str, str]]:
    """Count library rows matching all constraints except the counted row's group."""
    counts: Counter[tuple[str, str]] = Counter()
    for item in items:
        if not (
            _match_search_query(panel, item)
            and _match_status(panel, item)
            and _match_categories_and_authors(panel, item)
            and _match_troubleshooting(panel, item)
            and _match_properties(panel, item)
            and _match_hidden_tags(panel, item)
            and _match_sql_query(panel, item)
        ):
            continue
        sources_match = _match_sources(panel, item)
        tags_match = _match_tags(panel, item)
        dependencies_match = _match_dependencies(panel, item)
        if tags_match and dependencies_match:
            counts["sources", str(getattr(item, "source", ModSourceType.OFFSITE))] += 1
        if sources_match and tags_match:
            if str(getattr(item, "mod_uid", "")) in panel._cached_has_dependents_ids:
                counts["dependencies", "has_dependents"] += 1
        if sources_match and dependencies_match:
            if not has_user_tags(item):
                counts["tag_properties", "untagged"] += 1
            for name in {
                str(tag["name"])
                for tag in (getattr(item, "user_tags", None) or [])
                if isinstance(tag, dict) and tag.get("name")
            }:
                counts["tags", name] += 1
    return counts
