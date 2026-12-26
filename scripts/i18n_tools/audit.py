"""Run catalog inventory, pruning and translation audits."""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path

import yaml

from . import catalog as catalogs
from . import freshness, terminology
from .coverage import evaluate_locale_freshness
from .freshness import METADATA_DIR_NAME
from .hardcoded import report_hardcoded_scan
from .references import (
    display_path,
    extract_code_references,
    find_orphan_keys,
    invariant_only,
    usage_by_key,
)
from .report_commands import cmd_pr_impact
from .sync import (
    SyncError,
    checkpoint_path,
    load_checkpoint,
    load_migrations,
    migrations_path,
)
from .validation import check_translation_contracts, cmd_validate


def cmd_check_params(args: argparse.Namespace) -> int:
    src_path = Path(args.path) if hasattr(args, "path") and args.path else catalogs.SRC_DIR

    count, issues = check_translation_contracts(
        src_path, catalogs.read_catalog_paths(args.file, src_path)
    )
    if count == 0:
        print("✓ All translation contracts and parameters are valid.")
        return 0

    print(f"\nFound {count} translation contract issue(s):\n", file=sys.stderr)
    for issue in issues:
        print(f"  ✗ {issue}", file=sys.stderr)

    return 1 if any(i.startswith("Error") for i in issues) or getattr(args, "strict", False) else 0


def cmd_lint_hardcoded(args: argparse.Namespace) -> int:
    gui_dir = Path(args.path) if hasattr(args, "path") and args.path else catalogs.SRC_DIR / "gui"
    try:
        gui_dir.stat()
    except OSError as exc:
        print(
            f"{gui_dir}: error: {exc.strerror or exc}. Scan incomplete.",
            file=sys.stderr,
        )
        return 1
    findings, incomplete = report_hardcoded_scan(gui_dir, show_all=getattr(args, "show_all", False))
    return 1 if getattr(args, "strict", False) and (findings or incomplete) else 0


def cmd_inventory(args: argparse.Namespace) -> int:
    """Report English templates with all source locations, including legacy callers."""
    src = Path(args.path) if args.path else catalogs.SRC_DIR
    owner = args.owner
    if args.plugin:
        owner = f"plugin:{args.plugin}"
    if args.workflow:
        owner = f"workflow:{args.workflow}"
    try:
        entries, sources = catalogs.catalog_entries_and_sources(
            catalogs.read_catalog_paths(args.file, src)
        )
        refs = extract_code_references(src, set(entries))
    except (OSError, ValueError) as exc:
        print(exc, file=sys.stderr)
        return 1
    failed = False
    for ref in refs:
        if ref.error or (
            ref.ref_type in ("static", "annotated", "dynamic_exact") and ref.key not in entries
        ):
            print(
                f"{ref.file_rel}:{ref.line}: {ref.error or 'Missing English: ' + ref.key}",
                file=sys.stderr,
            )
            failed = True
    rows = []
    for key, calls in sorted(usage_by_key(refs, set(entries)).items()):
        catalog = sources[key]
        scope, _, local_key = key.rpartition("::")
        scope = scope or ("legacy" if catalog == catalogs.DEFAULT_PLUGIN_CATALOG else "app")
        if invariant_only(calls):
            continue
        if owner and owner != scope and not any(call.owner == owner for call in calls):
            continue
        usage = [
            dict(
                owner=call.owner,
                file=display_path(Path(call.file_rel)),
                line=call.line,
                context=call.context or call.func_name,
                kind=call.ref_type,
            )
            for call in calls
        ]
        rows.append(
            dict(
                owner=scope,
                file=display_path(catalog),
                key=local_key,
                english=entries[key],
                usage=usage,
            )
        )
    if owner and not rows:
        print(f"No English messages for {owner}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
    else:
        for row in rows:
            print(
                f"{row['owner']} {row['file']} {row['key']} = {json.dumps(row['english'], ensure_ascii=False)}"
            )
            if not row["usage"]:
                print("  No detected caller")
            for use in row["usage"]:
                print(
                    f"  {use['owner']} {use['file']}:{use['line']} {use['context']} ({use['kind']})"
                )
    return int(failed)


def cmd_find_orphans(args: argparse.Namespace) -> int:
    catalog_path = Path(args.file) if args.file else catalogs.DEFAULT_CATALOG
    src_path = Path(args.path) if hasattr(args, "path") and args.path else catalogs.SRC_DIR
    prune = getattr(args, "prune", False)

    exclusions: list[str] = []
    if hasattr(args, "exclude_prefix") and args.exclude_prefix:
        exclusions.extend(args.exclude_prefix)

    try:
        catalog_snapshot = catalog_path.read_bytes() if prune else b""
        orphans = find_orphan_keys(
            src_path,
            catalog_path if prune else catalogs.read_catalog_paths(args.file, src_path),
            tuple(exclusions),
            require_complete=prune,
        )
    except (OSError, UnicodeError, ValueError) as exc:
        print(f"Cannot determine orphan keys: {exc}", file=sys.stderr)
        return 1

    if getattr(args, "json", False):
        print(json.dumps(orphans, indent=2))
        return 0

    if prune:
        reviewed = set(getattr(args, "prune_key", None) or [])
        if not reviewed or not reviewed.issubset(orphans):
            print(
                "Pruning requires explicit reviewed --prune-key values from the current "
                "orphan preview; no keys changed.",
                file=sys.stderr,
            )
            return 1
        try:
            original = catalog_snapshot
            if catalog_path.read_bytes() != original:
                raise ValueError("Catalog changed since source analysis; rerun the preview")
            cat_data = catalogs.load_catalog(catalog_path)
            pruned_count = 0
            for o in reviewed:
                if catalogs.delete_nested(cat_data, o):
                    pruned_count += 1
            if catalog_path.read_bytes() != original:
                raise ValueError("Catalog changed during prune; rerun the preview")
            with tempfile.NamedTemporaryFile(
                mode="wb",
                dir=catalog_path.parent,
                prefix=f"{catalog_path.name}.",
                suffix=".bak",
                delete=False,
            ) as backup:
                backup.write(original)
                backup.flush()
                os.fsync(backup.fileno())
            catalogs.save_catalog_atomic(catalog_path, cat_data)
            print(
                f"✓ Pruned {pruned_count} reviewed key(s) from {catalog_path}; "
                f"original preserved at {backup.name}"
            )
        except Exception as exc:
            print(f"Error pruning catalog {catalog_path.name}: {exc}", file=sys.stderr)
            return 1
        return 0

    if not orphans:
        print("✓ No orphan translation keys detected.")
        return 0

    # Group by namespace
    by_ns: dict[str, list[str]] = {}
    for o in orphans:
        parts = o.split(".")
        ns = ".".join(parts[:3]) if len(parts) >= 3 else parts[0]
        by_ns.setdefault(ns, []).append(o)

    print(
        f"\nFound {len(orphans)} potentially orphan / unused catalog key(s) "
        f"across {len(by_ns)} namespace(s):\n",
        file=sys.stderr,
    )
    for ns, keys in sorted(by_ns.items()):
        print(f"  {ns} ({len(keys)}):", file=sys.stderr)
        limit = len(keys) if getattr(args, "show_all", False) else 5
        for k in keys[:limit]:
            print(f"    ✗ {k}", file=sys.stderr)
        if len(keys) > limit:
            print(f"    ... and {len(keys) - limit} more", file=sys.stderr)

    return 0


def cmd_audit(args: argparse.Namespace) -> int:
    """Run all i18n checks (validate, check-params, lint-hardcoded, find-orphans) in a single unified gate."""
    src_path = Path(args.path) if hasattr(args, "path") and args.path else catalogs.SRC_DIR
    catalog_paths = catalogs.read_catalog_paths(args.file, src_path)
    gui_dir = src_path / "gui" if (src_path / "gui").exists() else src_path

    # 1. Validate catalog syntax & dynamic code references
    val_args = argparse.Namespace(
        file=args.file,
        path=str(src_path),
        check_code=True,
        strict=getattr(args, "strict", False),
        warn_dynamic=True,
    )
    val_ret = cmd_validate(val_args)

    # 2. Check translation contracts & parameter parity
    contract_count, contract_issues = check_translation_contracts(src_path, catalog_paths)
    if contract_count == 0:
        print("✓ All translation contracts and parameters are valid.")
    else:
        print(
            f"Found {contract_count} translation contract issue(s):",
            file=sys.stderr,
        )
        for issue in contract_issues:
            print(f"  ✗ {issue}", file=sys.stderr)

    # 3. Scan GUI code for hardcoded UI strings
    hardcoded, hardcoded_incomplete = report_hardcoded_scan(
        gui_dir, show_all=getattr(args, "show_all", False)
    )

    # 4. Check for orphaned / unused translation keys
    exclusions: list[str] = []
    if hasattr(args, "exclude_prefix") and args.exclude_prefix:
        exclusions.extend(args.exclude_prefix)
    orphan_error = None
    try:
        orphans = find_orphan_keys(src_path, catalog_paths, tuple(exclusions))
    except (OSError, UnicodeError, ValueError) as exc:
        orphans = []
        orphan_error = str(exc)
        print(f"Error [ORPHAN-SCAN]: {exc}", file=sys.stderr)
    if orphan_error:
        print("Orphaned-key check could not complete.")
    elif not orphans:
        print("✓ Zero orphaned translation keys detected.")
    else:
        by_ns: dict[str, list[str]] = {}
        for o in orphans:
            parts = o.split(".")
            ns = ".".join(parts[:3]) if len(parts) >= 3 else parts[0]
            by_ns.setdefault(ns, []).append(o)
        print(
            f"Found {len(orphans)} potentially orphan / unused catalog key(s) across {len(by_ns)} namespace(s):",
            file=sys.stderr,
        )
        for ns, keys in sorted(by_ns.items()):
            print(f"  {ns} ({len(keys)}):", file=sys.stderr)
            limit = len(keys) if getattr(args, "show_all", False) else 5
            for k in keys[:limit]:
                print(f"    ✗ {k}", file=sys.stderr)
            if len(keys) > limit:
                print(f"    ... and {len(keys) - limit} more", file=sys.stderr)

    # Additional locales audit if auditing default catalog
    extra_issues: list[str] = []
    locales: dict[str, list[Path]] = {}
    metadata_checked = False
    if not args.file:
        for master in catalog_paths:
            for path in sorted(master.parent.glob("*.json")):
                if path.is_file() and path != master and not path.name.startswith("."):
                    locales.setdefault(path.name, []).append(path)
            meta_dir = master.parent / METADATA_DIR_NAME
            if meta_dir.is_dir():
                owner = catalogs.catalog_owner(master)
                for meta_file in sorted(meta_dir.glob("*.json")):
                    if not meta_file.is_file() or meta_file.name == catalogs.ALIASES_FILENAME:
                        continue
                    metadata_checked = True
                    try:
                        freshness.load_review_metadata(
                            meta_file,
                            expected_locale=meta_file.stem,
                            expected_owner=owner,
                        )
                    except ValueError as exc:
                        extra_issues.append(f"{meta_file}: {exc}")
                        print(f"  ✗ {meta_file}: {exc}", file=sys.stderr)
        for sync_file, loader in (
            (migrations_path(catalogs.DEFAULT_CATALOG), load_migrations),
            (checkpoint_path(catalogs.DEFAULT_CATALOG), load_checkpoint),
        ):
            if sync_file.is_file():
                metadata_checked = True
                try:
                    loader(sync_file)
                except (ValueError, SyncError) as exc:
                    extra_issues.append(f"{sync_file}: {exc}")
                    print(f"  ✗ {sync_file}: {exc}", file=sys.stderr)
        projection_base = (
            os.environ.get("I18N_BASE_REF")
            if src_path.resolve() == catalogs.SRC_DIR.resolve()
            else None
        )
        if projection_base:
            if cmd_pr_impact(
                argparse.Namespace(file=None, path=str(src_path), base_ref=projection_base)
            ):
                extra_issues.append("Projected translation contracts failed")
        elif locales:
            print(
                f"\n[Additional Locales] Auditing {len(locales)} community translation locale(s)..."
            )
            for name, paths in sorted(locales.items()):
                cnt, issues = check_translation_contracts(
                    src_path, tuple(paths), master_path=catalog_paths
                )
                if cnt > 0:
                    for iss in issues:
                        extra_issues.append(f"{name}: {iss}")
                        print(f"  ✗ {name}: {iss}", file=sys.stderr)
                else:
                    locale_code = Path(name).stem
                    report = evaluate_locale_freshness(
                        src_path, locale_code, catalog_paths=catalog_paths
                    )
                    print(
                        f"  ✓ {name}: {report.missing} missing (English fallback), "
                        f"{report.outdated} outdated, "
                        f"{report.current}/{report.english_total} current"
                    )
        docs_dir = (
            catalogs.ROOT / "docs"
            if src_path.resolve() == catalogs.SRC_DIR.resolve()
            else src_path.parent / "docs"
        )
        if (docs_dir / "terminology.yaml").is_file() and (
            src_path.resolve() == catalogs.SRC_DIR.resolve() or (docs_dir / "terminology").is_dir()
        ):
            metadata_checked = True
            try:
                stale_glossaries, stale_guidance = terminology.sync_glossaries(
                    docs_dir, write=False
                )
                if stale_glossaries:
                    for gpath in stale_glossaries:
                        if projection_base and gpath.is_relative_to(docs_dir / "wiki/locales"):
                            continue
                        msg = (
                            f"terminology: stale generated glossary '{display_path(gpath)}' "
                            "(run python scripts/terminology.py --write)"
                        )
                        extra_issues.append(msg)
                        print(f"  ✗ {msg}", file=sys.stderr)
                else:
                    note = (
                        f" ({len(stale_guidance)} stale guidance item(s))" if stale_guidance else ""
                    )
                    print(f"  ✓ Terminology & generated glossaries are up to date{note}")
            except (OSError, ValueError, yaml.YAMLError) as exc:
                msg = f"terminology: {exc}"
                extra_issues.append(msg)
                print(f"  ✗ {msg}", file=sys.stderr)

        wiki_dir = docs_dir / "wiki"
        if (wiki_dir / "locales").is_dir():
            from dunamodmanager.core.services.wiki_docs_service import WikiDocsService

            help_reports = WikiDocsService.validate_localized_wiki(wiki_dir)
            if help_reports:
                metadata_checked = True
                print(f"\n[Localized Help] Auditing {len(help_reports)} Help locale(s)...")
                for hrep in help_reports:
                    if hrep.errors:
                        for err in hrep.errors:
                            extra_issues.append(f"help/{hrep.locale}: {err}")
                            print(f"  ✗ help/{hrep.locale}: {err}", file=sys.stderr)
                    else:
                        print(
                            f"  ✓ help/{hrep.locale}: {len(hrep.current)} current, "
                            f"{len(hrep.outdated)} outdated, {len(hrep.withdrawn)} withdrawn, "
                            f"{len(hrep.missing)} missing (English fallback)"
                        )

    print("\nAudit Summary")
    val_status = "PASSED" if val_ret == 0 else "FAILED"
    contract_status = (
        "PASSED" if not any(i.startswith("Error") for i in contract_issues) else "FAILED"
    )
    hardcoded_summary = (
        "FAILED (incomplete scan)"
        if hardcoded_incomplete
        else (f"{hardcoded} found" if hardcoded else "Clean (0)")
    )
    orphans_summary = (
        "FAILED (incomplete scan)"
        if orphan_error
        else (f"{len(orphans)} found" if orphans else "Clean (0)")
    )

    print(f"  1. Syntax & Code References:  {val_status}")
    print(f"  2. Contract & Params Parity:  {contract_status} ({contract_count} issues)")
    print(f"  3. Hardcoded UI Strings:      {hardcoded_summary}")
    print(f"  4. Orphaned Catalog Keys:     {orphans_summary}")
    if locales or metadata_checked:
        extra_status = "PASSED" if not extra_issues else f"FAILED ({len(extra_issues)} issues)"
        print(f"  5. Additional Locales:        {extra_status}")

    has_fatal_errors = (
        val_ret != 0
        or orphan_error is not None
        or any(i.startswith("Error") for i in contract_issues)
        or len(extra_issues) > 0
        or (
            getattr(args, "strict", False)
            and (hardcoded or hardcoded_incomplete or orphans or contract_issues)
        )
    )
    return 1 if has_fatal_errors else 0
