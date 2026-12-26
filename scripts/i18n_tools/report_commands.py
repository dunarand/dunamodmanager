"""Generate status, dashboard and pull request reports."""

from __future__ import annotations

import argparse
import datetime
import json
import sys
from pathlib import Path
from typing import Any

from dunamodmanager.core.message_contracts import (
    locale_entry_problem,
    translation_contract_error,
)

from . import catalog as catalogs
from .coverage import evaluate_locale_freshness
from .freshness import (
    FreshnessState,
    LocaleFreshnessReport,
    format_percentage,
    validate_locale_code,
)
from .history import commit, git_masters, load_git_catalog
from .references import CodeReference, extract_code_references, invariant_only, usage_by_key
from .report import (
    ComponentTotals,
    DashboardData,
    analyze_pr_impact,
    render_dashboard_markdown,
    render_locale_details,
    render_pr_impact_markdown,
)
from .review_commands import collect_pending_items, help_queue
from .sync import (
    SyncError,
    checkpoint_path,
    load_checkpoint,
)


def cmd_pr_impact(args: argparse.Namespace) -> int:
    """Run read-only PR validation on the projected synchronized tree and emit an impact report."""
    src_dir = Path(args.path) if getattr(args, "path", None) else catalogs.SRC_DIR
    try:
        catalog_paths = catalogs.read_catalog_paths(args.file, src_dir, include_retired=True)
        owner_masters = {catalogs.catalog_owner(path): path for path in catalog_paths}
        locales = catalogs.discover_locales(catalog_paths)
        all_entries, _ = catalogs.catalog_entries_and_sources(
            tuple(p for p in catalog_paths if p.is_file())
        )
        usage: dict[str, list[CodeReference]] = {}
        if src_dir.is_dir():
            refs = extract_code_references(src_dir, set(all_entries))
            usage = usage_by_key(refs, set(all_entries))
        invariant_by_owner: dict[str, frozenset[str]] = {}
        for owner, master in owner_masters.items():
            prefix = catalogs.catalog_prefix(master)
            en_flat = dict(catalogs.flatten_catalog(catalogs.load_catalog(master)))
            invariant_by_owner[owner] = frozenset(
                k for k in en_flat if invariant_only(usage.get(prefix + k, []))
            )

        base_ref = getattr(args, "base_ref", None)
        base_english: dict[str, dict[str, Any]] = {}
        base_locales: dict[str, dict[str, dict[str, Any]]] | None = None
        if base_ref:
            base_ref = commit(base_ref)
            base_locales = {}
            for owner, master in (git_masters(base_ref) | owner_masters).items():
                raw_en = load_git_catalog(base_ref, master)
                base_english[owner] = (
                    dict(catalogs.flatten_catalog(raw_en)) if raw_en is not None else {}
                )
                for locale in locales:
                    raw_loc = load_git_catalog(base_ref, master.parent / f"{locale}.json")
                    if raw_loc is not None:
                        base_locales.setdefault(locale, {})[owner] = dict(
                            catalogs.flatten_catalog(raw_loc, master_keys=set(base_english[owner]))
                        )
        else:
            for owner, master in owner_masters.items():
                base_english[owner] = dict(catalogs.flatten_catalog(catalogs.load_catalog(master)))

        report = analyze_pr_impact(
            owner_masters=owner_masters,
            default_catalog=catalogs.DEFAULT_CATALOG,
            locales=locales,
            base_english=base_english,
            base_locales=base_locales,
            load_catalog_fn=catalogs.load_catalog,
            flatten_catalog_fn=catalogs.flatten_catalog,
            contract_error_fn=translation_contract_error,
            invariant_keys_by_owner=invariant_by_owner,
        )
    except (OSError, ValueError, SyncError, json.JSONDecodeError) as exc:
        print(f"PR impact analysis failed: {exc}", file=sys.stderr)
        return 1

    rendered = render_pr_impact_markdown(report)
    out_file = getattr(args, "output", None)
    if out_file:
        out_path = Path(out_file)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered, encoding="utf-8")
    else:
        print(rendered, end="")

    return 0 if report.passed else 1


def cmd_dashboard(args: argparse.Namespace) -> int:
    """Render the pinned GitHub translation progress dashboard Markdown."""
    src_dir = Path(args.path) if getattr(args, "path", None) else catalogs.SRC_DIR
    try:
        catalog_paths = catalogs.read_catalog_paths(args.file, src_dir)
        locales = catalogs.discover_locales(catalog_paths)
        reports = tuple(
            evaluate_locale_freshness(src_dir, locale, catalog_paths=catalog_paths)
            for locale in locales
        )
        checkpoint = load_checkpoint(checkpoint_path(catalogs.DEFAULT_CATALOG))
    except (OSError, ValueError, SyncError, json.JSONDecodeError) as exc:
        print(f"Dashboard generation failed: {exc}", file=sys.stderr)
        return 1

    now_iso = datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    refreshed_at = getattr(args, "refreshed_at", None) or now_iso
    sync_status = getattr(args, "sync_status", None) or "ok"
    last_ok = getattr(args, "last_successful_refresh", None)
    if last_ok is None and sync_status == "ok":
        last_ok = refreshed_at

    wiki_dir = (
        catalogs.ROOT / "docs" / "wiki"
        if src_dir.resolve() == catalogs.SRC_DIR.resolve()
        else src_dir.parent / "docs" / "wiki"
    )
    help_totals_by_locale: dict[str, ComponentTotals] = {}
    if (wiki_dir / "locales").is_dir():
        from dunamodmanager.core.services.wiki_docs_service import WikiDocsService

        for hrep in WikiDocsService.validate_localized_wiki(wiki_dir):
            present = len(hrep.current) + len(hrep.outdated)
            total = present + len(hrep.missing) + len(hrep.withdrawn)
            help_totals_by_locale[hrep.locale] = ComponentTotals(
                name="Help",
                total=total,
                present=present,
                current=len(hrep.current),
                outdated=len(hrep.outdated),
                missing=len(hrep.missing) + len(hrep.withdrawn),
            )

    reports += tuple(
        evaluate_locale_freshness(src_dir, locale, catalog_paths=catalog_paths)
        for locale in sorted(set(help_totals_by_locale) - set(locales))
    )
    if directory := getattr(args, "details_dir", None):
        destination = Path(directory)
        destination.mkdir(exist_ok=True, parents=True)
        for report in reports:
            items = collect_pending_items(
                src_dir, report.locale, docs_dir=wiki_dir.parent, catalog_paths=catalog_paths
            )
            items.extend(help_queue(wiki_dir, report.locale))
            (destination / f"{report.locale}.html").write_text(
                render_locale_details(report.locale, items), encoding="utf-8"
            )
    data = DashboardData(
        analyzed_revision=getattr(args, "revision", None) or "unknown",
        refreshed_at=refreshed_at,
        last_successful_refresh=last_ok,
        checkpoint_revision=checkpoint.last_synced_revision,
        sync_status=sync_status,
        sync_detail=getattr(args, "sync_detail", None),
        repo_url=getattr(args, "repo_url", None),
        open_sync_pr_url=getattr(args, "open_sync_pr_url", None),
        locale_reports=reports,
        help_totals_by_locale=help_totals_by_locale,
    )
    rendered = render_dashboard_markdown(data)
    out_file = getattr(args, "output", None)
    if out_file:
        out_path = Path(out_file)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered, encoding="utf-8")
    else:
        print(rendered, end="")
    return 0


def _resolve_owner_filter(args: argparse.Namespace) -> str | None:
    if getattr(args, "plugin", None):
        return f"plugin:{args.plugin}"
    if getattr(args, "workflow", None):
        return f"workflow:{args.workflow}"
    return getattr(args, "owner", None)


def _print_locale_freshness_report(
    report: LocaleFreshnessReport, *, verbose: bool = False, show_all: bool = False
) -> None:
    print(
        f"\nLocale: {report.locale} "
        f"[Coverage: {format_percentage(report.coverage)}, "
        f"Freshness: {format_percentage(report.freshness)}]"
    )
    print(
        f"  Totals: {report.present} / {report.english_total} present, "
        f"{report.current} / {report.english_total} current, "
        f"{report.outdated} outdated, {report.missing} missing, "
        f"{report.obsolete} obsolete"
    )
    for owner in report.owners:
        print(
            f"  Owner {owner.owner}: "
            f"coverage={format_percentage(owner.coverage)} ({owner.present}/{owner.english_total}), "
            f"freshness={format_percentage(owner.freshness)} ({owner.current}/{owner.english_total}), "
            f"outdated={owner.outdated}, missing={owner.missing}, obsolete={owner.obsolete}"
        )
        if owner.metadata_error:
            print(f"    Warning: {owner.metadata_error}", file=sys.stderr)
        if verbose:
            for label, state in (
                ("Outdated", FreshnessState.OUTDATED),
                ("Missing", FreshnessState.MISSING),
                ("Obsolete", FreshnessState.OBSOLETE),
            ):
                entries = [e for e in owner.entries if e.state is state]
                if not entries:
                    continue
                print(f"    {label} keys:")
                limit = len(entries) if show_all else 10
                for entry in entries[:limit]:
                    suffix = (
                        f" ({entry.reason})"
                        if state is FreshnessState.OUTDATED and entry.reason
                        else ""
                    )
                    print(f"      - {entry.key}{suffix}")
                if len(entries) > limit:
                    print(f"      ... and {len(entries) - limit} more")


def _cmd_status_owner_aware(args: argparse.Namespace) -> int:
    src_dir = Path(args.path) if getattr(args, "path", None) else catalogs.SRC_DIR
    owner_filter = _resolve_owner_filter(args)
    try:
        catalog_paths = catalogs.read_catalog_paths(args.file, src_dir)
    except (OSError, ValueError) as exc:
        print(exc, file=sys.stderr)
        return 1

    if owner_filter is not None and not any(
        catalogs.catalog_owner(path) == owner_filter for path in catalog_paths
    ):
        print(f"No catalog owner found matching '{owner_filter}'", file=sys.stderr)
        return 1

    target_locale = getattr(args, "locale", None)
    if target_locale:
        locale_code = Path(target_locale).stem if target_locale.endswith(".json") else target_locale
        try:
            locale_codes = [validate_locale_code(locale_code)]
        except ValueError as exc:
            print(exc, file=sys.stderr)
            return 1
    else:
        locale_codes = catalogs.discover_locales(catalog_paths)

    if not locale_codes:
        if getattr(args, "json", False):
            print(json.dumps({"locales": []}, indent=2))
        else:
            print("No additional locale catalogs found.")
        return 0

    reports: list[LocaleFreshnessReport] = []
    for locale in locale_codes:
        try:
            reports.append(
                evaluate_locale_freshness(
                    src_dir,
                    locale,
                    catalog_paths=catalog_paths,
                    owner_filter=owner_filter,
                )
            )
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            print(f"Error evaluating locale {locale}: {exc}", file=sys.stderr)
            return 1

    verbose = getattr(args, "verbose", False)
    if getattr(args, "json", False):
        if target_locale:
            print(
                json.dumps(
                    reports[0].to_dict(include_entries=verbose), indent=2, ensure_ascii=False
                )
            )
        else:
            print(
                json.dumps(
                    {"locales": [r.to_dict(include_entries=verbose) for r in reports]},
                    indent=2,
                    ensure_ascii=False,
                )
            )
        return 0

    print("=" * 60)
    print("       Translation Status, Coverage & Freshness")
    print("=" * 60)
    show_all = getattr(args, "show_all", False)
    for report in reports:
        _print_locale_freshness_report(report, verbose=verbose, show_all=show_all)
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    """Report translation completion status, coverage, and freshness for locales."""
    use_owner_aware = (
        not args.file or getattr(args, "json", False) or _resolve_owner_filter(args) is not None
    )
    if use_owner_aware:
        return _cmd_status_owner_aware(args)

    master_path = Path(args.file) if args.file else catalogs.DEFAULT_CATALOG
    translations_dir = master_path.parent
    try:
        master_data = catalogs.load_catalog(master_path)
    except Exception as e:
        print(f"Error loading master catalog {master_path}: {e}", file=sys.stderr)
        return 1

    master_flat = dict(catalogs.flatten_catalog(master_data))
    total_master_keys = len(master_flat)

    target_locale = getattr(args, "locale", None)
    if target_locale:
        loc_path = (
            translations_dir / f"{target_locale}.json"
            if not target_locale.endswith(".json")
            else Path(target_locale)
        )
        target_files = [loc_path]
    else:
        target_files = [
            f
            for f in sorted(translations_dir.glob("*.json"))
            if f.is_file() and f.resolve() != master_path.resolve() and not f.name.startswith(".")
        ]

    if not target_files:
        print("No additional locale catalogs found in translations directory.")
        print(f"Master catalog: {master_path.name} ({total_master_keys} keys)")
        return 0

    print("=" * 60)
    print("           Translation Status & Coverage")
    print(f"Master Catalog: {master_path.name} ({total_master_keys} keys)")
    print("=" * 60)

    result = 0
    master_keys = set(master_flat)
    for tf in target_files:
        if not tf.is_file():
            print(f"Locale catalog not found: {tf}", file=sys.stderr)
            result = 1
            continue
        try:
            target_data = catalogs.load_catalog(tf)
        except Exception as e:
            print(f"Error reading {tf.name}: {e}", file=sys.stderr)
            result = 1
            continue

        target_flat = dict(catalogs.flatten_catalog(target_data, master_keys=master_keys))
        shared_keys = master_keys & target_flat.keys()
        missing_keys = master_keys - target_flat.keys()
        extra_keys = target_flat.keys() - master_keys
        invalid_keys = {
            k for k in shared_keys if locale_entry_problem(target_flat[k], master_flat[k])
        }
        untranslated_keys = {
            k for k in shared_keys - invalid_keys if target_flat[k] == master_flat[k]
        }
        translated_keys = shared_keys - invalid_keys - untranslated_keys
        coverage_pct = (
            (len(translated_keys) / total_master_keys * 100) if total_master_keys > 0 else 100.0
        )

        status_tag = (
            "COMPLETE" if len(translated_keys) == total_master_keys else f"{coverage_pct:.1f}%"
        )
        print(f"\nLocale: {tf.stem} [{status_tag}]")
        print(f"  Translated: {len(translated_keys)} / {total_master_keys} keys")
        print(f"  Untranslated: {len(untranslated_keys)} keys")
        print(f"  Missing:    {len(missing_keys)} keys")
        print(f"  Extra:      {len(extra_keys)} keys")
        if invalid_keys:
            print(f"  Invalid:    {len(invalid_keys)} keys")

        if getattr(args, "verbose", False):
            for label, keys in (
                ("Missing", missing_keys),
                ("Untranslated", untranslated_keys),
                ("Extra", extra_keys),
                ("Invalid", invalid_keys),
            ):
                if not keys:
                    continue
                print(f"  {label} keys:")
                limit = len(keys) if getattr(args, "show_all", False) else 10
                for k in sorted(keys)[:limit]:
                    print(f"    - {k}")
                if len(keys) > limit:
                    print(f"    ... and {len(keys) - limit} more")

    return result
