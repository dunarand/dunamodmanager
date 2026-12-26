"""Evaluate locale coverage using source references and review metadata."""

from __future__ import annotations

from pathlib import Path

from . import catalog as catalogs
from . import freshness, terminology
from .freshness import (
    LocaleFreshnessReport,
    OwnerFreshnessReport,
    evaluate_owner_freshness,
    metadata_path,
    validate_locale_code,
)
from .references import CodeReference, extract_code_references, invariant_only, usage_by_key
from .review import matches_owner_scope


def evaluate_locale_freshness(
    src_dir: Path,
    locale: str,
    *,
    catalog_paths: tuple[Path, ...] | None = None,
    owner_filter: str | None = None,
    component: str | None = None,
    plugin: str | None = None,
    workflow: str | None = None,
    strict_metadata: bool = False,
) -> LocaleFreshnessReport:
    """Evaluate per-owner translation coverage and freshness for a locale."""
    safe_locale = validate_locale_code(locale)
    paths = (
        catalog_paths if catalog_paths is not None else catalogs.read_catalog_paths(None, src_dir)
    )
    all_entries, _ = catalogs.catalog_entries_and_sources(paths)
    usage: dict[str, list[CodeReference]] = {}
    if src_dir.is_dir():
        refs = extract_code_references(src_dir, set(all_entries))
        usage = usage_by_key(refs, set(all_entries))

    reports: list[OwnerFreshnessReport] = []
    for master in paths:
        owner = catalogs.catalog_owner(master)
        if not matches_owner_scope(
            owner,
            component=component,
            owner_filter=owner_filter,
            plugin=plugin,
            workflow=workflow,
        ):
            continue
        prefix = catalogs.catalog_prefix(master)
        english_entries = dict(catalogs.flatten_catalog(catalogs.load_catalog(master)))
        invariant_keys = {
            key for key in english_entries if invariant_only(usage.get(prefix + key, []))
        }
        locale_file = master.parent / f"{safe_locale}.json"
        if locale_file.is_file():
            locale_entries = dict(
                catalogs.flatten_catalog(
                    catalogs.load_catalog(locale_file), master_keys=set(english_entries)
                )
            )
        else:
            locale_entries = {}

        meta_file = metadata_path(master, safe_locale)
        meta_error: str | None = None
        try:
            records = freshness.load_review_metadata(
                meta_file, expected_locale=safe_locale, expected_owner=owner
            )
        except ValueError as exc:
            if strict_metadata:
                raise
            records = {}
            meta_error = str(exc)

        reports.append(
            evaluate_owner_freshness(
                owner,
                english_file=master,
                locale_file=locale_file,
                metadata_file=meta_file,
                english_entries=english_entries,
                locale_entries=locale_entries,
                review_records=records,
                invariant_keys=invariant_keys,
                metadata_error=meta_error,
            )
        )

    return LocaleFreshnessReport(locale=safe_locale, owners=tuple(reports))


def validate_community_locale(locale: str) -> str:
    safe_locale = validate_locale_code(locale)
    if safe_locale.casefold() == terminology.DEFAULT_LOCALE.casefold():
        raise ValueError(
            f"'{safe_locale}' is the source locale and cannot be targeted as a community locale."
        )
    return safe_locale
