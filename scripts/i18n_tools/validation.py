"""Validate catalog entries, locale resources and call-site contracts."""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

import yaml

from dunamodmanager.core.message_contracts import (
    format_fields,
    locale_entry_problem,
    markup_error,
    markup_signature,
    placeholders_match,
)

from . import catalog as catalogs
from . import freshness, terminology
from .coverage import evaluate_locale_freshness, validate_community_locale
from .freshness import (
    format_percentage,
    metadata_path,
)
from .references import extract_code_references
from .review import matches_owner_scope


def _cmd_validate_locale(args: argparse.Namespace) -> int:
    """Validate a single locale using the same contract and metadata checks as CI."""
    src_dir = Path(args.path) if getattr(args, "path", None) else catalogs.SRC_DIR
    docs_dir = (
        Path(args.docs)
        if getattr(args, "docs", None)
        else (
            catalogs.ROOT / "docs"
            if src_dir.resolve() == catalogs.SRC_DIR.resolve()
            else src_dir.parent / "docs"
        )
    )
    try:
        locale = validate_community_locale(args.locale)
        catalog_paths = catalogs.read_catalog_paths(args.file, src_dir)
    except (OSError, ValueError) as exc:
        print(exc, file=sys.stderr)
        return 1

    component = getattr(args, "component", None)
    owner_filter = getattr(args, "owner", None)
    plugin = getattr(args, "plugin", None)
    workflow = getattr(args, "workflow", None)
    is_full_validation = not any((args.file, component, owner_filter, plugin, workflow))

    selected_masters = tuple(
        master
        for master in catalog_paths
        if matches_owner_scope(
            catalogs.catalog_owner(master),
            component=component,
            owner_filter=owner_filter,
            plugin=plugin,
            workflow=workflow,
        )
    )
    if not selected_masters:
        if component and component.strip().lower() == "help":
            wiki_dir = docs_dir / "wiki"
            if (wiki_dir / "locales" / locale).exists() or (
                wiki_dir / "locales" / locale
            ).is_symlink():
                from dunamodmanager.core.services.wiki_docs_service import WikiDocsService

                help_reports = WikiDocsService.validate_localized_wiki(wiki_dir, locale=locale)
                help_errors = [err for rep in help_reports for err in rep.errors]
                if help_errors:
                    for err in help_errors:
                        print(f"  ✗ help/{locale}: {err}", file=sys.stderr)
                    return 1
                rep = help_reports[0]
                print(
                    f"✓ Locale '{locale}' (help): {len(rep.current)} current, "
                    f"{len(rep.outdated)} outdated, {len(rep.withdrawn)} withdrawn, "
                    f"{len(rep.missing)} missing."
                )
                return 0
            print(f"✓ Locale '{locale}' (help): 0 Help translations to validate.")
            return 0
        print("No catalog owners matched the requested filter.", file=sys.stderr)
        return 1

    errors: list[str] = []
    locale_paths: list[Path] = []
    for master in selected_masters:
        loc_file = master.parent / f"{locale}.json"
        if loc_file.is_file():
            locale_paths.append(loc_file)
        meta_file = metadata_path(master, locale)
        if meta_file.is_file():
            try:
                freshness.load_review_metadata(
                    meta_file, expected_locale=locale, expected_owner=catalogs.catalog_owner(master)
                )
            except ValueError as exc:
                errors.append(str(exc))

    if locale_paths:
        cnt, issues = check_translation_contracts(
            src_dir, tuple(locale_paths), master_path=selected_masters
        )
        if cnt > 0:
            errors.extend(issue for issue in issues if issue.startswith("Error"))

    # Validate localized Help pages during full locale validation.
    if is_full_validation:
        wiki_dir = docs_dir / "wiki"
        if (wiki_dir / "locales" / locale).exists() or (wiki_dir / "locales" / locale).is_symlink():
            from dunamodmanager.core.services.wiki_docs_service import WikiDocsService

            help_reports = WikiDocsService.validate_localized_wiki(wiki_dir, locale=locale)
            for rep in help_reports:
                for err in rep.errors:
                    errors.append(f"help/{locale}: {err}")

    # Validate optional locale terminology companion and generated glossary when present.
    if (docs_dir / "terminology.yaml").is_file() and (
        (docs_dir / "terminology" / f"{locale}.yaml").exists()
        or (docs_dir / "terminology" / f"{locale}.yaml").is_symlink()
    ):
        try:
            stale_files, _stale_guidance = terminology.sync_glossaries(
                docs_dir, write=False, locale=locale
            )
            for stale_file in stale_files:
                errors.append(
                    f"Localized glossary '{stale_file}' is stale. "
                    "Run python scripts/terminology.py --write"
                )
        except (OSError, ValueError, yaml.YAMLError) as exc:
            errors.append(f"Terminology companion error for '{locale}': {exc}")

    if errors:
        for err in errors:
            print(f"  ✗ {err}", file=sys.stderr)
        print(
            f"\nLocale validation failed for '{locale}' with {len(errors)} error(s).",
            file=sys.stderr,
        )
        return 1

    report = evaluate_locale_freshness(
        src_dir,
        locale,
        catalog_paths=selected_masters,
    )
    print(
        f"✓ Locale '{locale}' is valid "
        f"(coverage={format_percentage(report.coverage)}, "
        f"freshness={format_percentage(report.freshness)}, "
        f"{report.current} current, {report.outdated} outdated, "
        f"{report.missing} missing, {report.obsolete} obsolete)."
    )
    return 0


def cmd_validate(args: argparse.Namespace) -> int:
    if getattr(args, "locale", None):
        return _cmd_validate_locale(args)
    try:
        src_dir = Path(args.path) if getattr(args, "path", None) else catalogs.SRC_DIR
        entries, sources = catalogs.catalog_entries_and_sources(
            catalogs.read_catalog_paths(args.file, src_dir)
        )
    except (OSError, ValueError) as exc:
        print(exc, file=sys.stderr)
        return 1

    catalog_keys = set(entries)
    errors = 0

    # 1. Check actual format grammar, including plural variants.
    for k, v in entries.items():
        if problem := locale_entry_problem(v, v):
            print(f"{sources[k]}: error [{k}]: {problem}", file=sys.stderr)
            errors += 1
        if isinstance(v, str):
            try:
                format_fields(v)
            except ValueError as exc:
                print(f"{sources[k]}: error [{k}]: Invalid format template: {exc}", file=sys.stderr)
                errors += 1
        elif isinstance(v, dict):
            for variant, variant_val in v.items():
                if isinstance(variant_val, str):
                    try:
                        format_fields(variant_val)
                    except ValueError as exc:
                        print(
                            f"{sources[k]}: error [{k}.{variant}]: Invalid format template: {exc}",
                            file=sys.stderr,
                        )
                        errors += 1
        else:
            print(
                f"{sources[k]}: error [{k}]: Catalog value must be a string or plural object",
                file=sys.stderr,
            )
            errors += 1

    # 2. Check code references if requested or default
    if args.check_code:
        refs = extract_code_references(src_dir, catalog_keys)
        missing_by_key: dict[str, list[str]] = {}
        pattern_errors: list[tuple[str, str, int]] = []
        dynamic_warnings: list[tuple[str, str, int]] = []

        for ref in refs:
            if ref.ref_type == "scan_error":
                print(f"{ref.file_rel}:{ref.line}: error [SCAN]: {ref.error}", file=sys.stderr)
                errors += 1
            elif ref.ref_type in ("static", "dynamic_exact", "annotated"):
                if ref.key not in catalog_keys:
                    missing_by_key.setdefault(ref.key, []).append(f"{ref.file_rel}:{ref.line}")
            elif ref.error and ref.ref_type in ("dynamic_pattern", "dynamic_prefix"):
                pattern_errors.append((ref.error, ref.file_rel, ref.line))
            elif ref.ref_type == "warn_dynamic":
                dynamic_warnings.append((ref.key, ref.file_rel, ref.line))

        if missing_by_key:
            print(
                f"\nMissing {len(missing_by_key)} translation key(s) referenced in source code:",
                file=sys.stderr,
            )
            for m in sorted(missing_by_key):
                for location in missing_by_key[m][:3]:
                    print(f"{location}: error: Missing translation key '{m}'", file=sys.stderr)
            errors += len(missing_by_key)

        if pattern_errors:
            print(
                f"\nFailed dynamic expression matching ({len(pattern_errors)}):",
                file=sys.stderr,
            )
            for err, f_rel, line in pattern_errors:
                print(f"{f_rel}:{line}: error: {err}", file=sys.stderr)
            errors += len(pattern_errors)

        if dynamic_warnings and getattr(args, "warn_dynamic", True):
            print(
                f"\nUnresolvable dynamic expression(s) ({len(dynamic_warnings)}):",
                file=sys.stderr,
            )
            for expr, f_rel, line in dynamic_warnings:
                print(
                    f"{f_rel}:{line}: warning [WARN-DYNAMIC]: translate({expr}) "
                    "— annotate with '# i18n-keys: ...' if valid",
                    file=sys.stderr,
                )
            if getattr(args, "strict", False):
                errors += len(dynamic_warnings)

    if not args.file:
        for issue in catalogs.validate_aliases(
            catalogs.aliases_path(catalogs.DEFAULT_CATALOG), entries
        ):
            print(f"error [ALIASES]: {issue}", file=sys.stderr)
            errors += 1

    if errors == 0:
        print(f"✓ Translation catalog is valid ({len(catalog_keys)} keys checked).")
        return 0
    else:
        print(f"\nValidation failed with {errors} error(s).", file=sys.stderr)
        return 1


def check_translation_contracts(
    src_dir: Path,
    catalog_path: Path | tuple[Path, ...] = catalogs.DEFAULT_CATALOG,
    *,
    master_path: Path | tuple[Path, ...] | None = None,
) -> tuple[int, list[str]]:
    """Check translation parameter parity, plural contracts, and Pango markup sanitation."""
    paths = (catalog_path,) if isinstance(catalog_path, Path) else catalog_path
    masters = (master_path,) if isinstance(master_path, Path) else master_path
    try:
        master_entries = catalogs.load_catalog_entries(masters) if masters is not None else {}
        cat_entries, sources = catalogs.catalog_entries_and_sources(
            paths, master_keys=set(master_entries)
        )
    except (OSError, ValueError) as exc:
        return 1, [f"Error [CATALOG]: {exc}"]
    catalog_keys = set(master_entries or cat_entries)
    refs = extract_code_references(src_dir, catalog_keys)

    markup_regex = re.compile(r"<(b|i|u|tt|span|a|big|small)[> ]")
    issues: list[str] = [
        f"Error [SCAN] {ref.file_rel}:{ref.line}: {ref.error}"
        for ref in refs
        if ref.ref_type == "scan_error"
    ]

    markup_keys = {r.key for r in refs if r.func_name == "translate_markup"}
    # 1. Check locale structure and catalog markup
    for k, v in cat_entries.items():
        if master_path is not None:
            if k not in master_entries:
                issues.append(
                    f"Error [UNKNOWN-KEY] {sources[k]}: Catalog key '{k}' is absent from the master catalog"
                )
            if problem := locale_entry_problem(v, master_entries.get(k)):
                issues.append(f"Error [LOCALE-STRUCTURE] {sources[k]}: Catalog key '{k}' {problem}")
        master = master_entries.get(k)
        variants = v.items() if isinstance(v, dict) else [("other", v)]
        for category, tmpl in variants:
            if not isinstance(tmpl, str):
                continue
            original = (
                master.get(category, master.get("other")) if isinstance(master, dict) else master
            )
            try:
                format_fields(tmpl)
                if isinstance(original, str) and not placeholders_match(
                    original, tmpl, isinstance(master, dict)
                ):
                    issues.append(
                        f"Error [PLACEHOLDERS] {sources[k]}: '{k}.{category}' differs from English"
                    )
            except ValueError as exc:
                issues.append(f"Error [INVALID-FORMAT] {sources[k]}: '{k}': {exc}")
            invalid_markup = markup_error(tmpl, required=k in markup_keys)
            if (
                isinstance(original, str)
                and not invalid_markup
                and markup_signature(original) != markup_signature(tmpl)
            ):
                issues.append(
                    f"Error [MARKUP-MISMATCH] {sources[k]}: '{k}.{category}' differs from English"
                )
            if invalid_markup:
                issues.append(
                    f"Error [INVALID-MARKUP] {sources[k]}: Catalog key '{k}': {invalid_markup}"
                )
            if "<code>" in tmpl or "</code>" in tmpl:
                issues.append(
                    f"Error [FORBIDDEN-CODE-TAG] {sources[k]}: Catalog key '{k}' contains deprecated <code> tag; "
                    "use <tt> for Pango monospace."
                )

    # 2. Check code call-site contracts
    for ref in refs:
        if ref.key not in cat_entries:
            continue
        val = cat_entries[ref.key]
        is_plural_dict = isinstance(val, dict)

        # Plural vs flat contract
        if is_plural_dict and ref.func_name == "translate_config_text":
            issues.append(
                f"Error [PLURAL-MISMATCH] {ref.file_rel}:{ref.line}: "
                f"YAML display text requires a string for key '{ref.key}'."
            )
        elif is_plural_dict and ref.func_name in ("translate", "translate_markup", "t"):
            issues.append(
                f"Error [PLURAL-MISMATCH] {ref.file_rel}:{ref.line}: "
                f'called {ref.func_name}("{ref.key}") on plural dict; must use translate_plural().'
            )
        elif not is_plural_dict and ref.func_name == "translate_plural":
            issues.append(
                f"Error [FLAT-MISMATCH] {ref.file_rel}:{ref.line}: "
                f'called translate_plural("{ref.key}") on flat string; '
                "key must have plural variants."
            )

        # Pango markup sanitation
        if (
            isinstance(val, str)
            and markup_regex.search(val)
            and ref.func_name in ("translate", "t")
        ):
            issues.append(
                f"Warning [MARKUP-WITHOUT-translate_markup] {ref.file_rel}:{ref.line}: "
                f'called {ref.func_name}("{ref.key}") but catalog value contains Pango XML markup; '
                "should use translate_markup() to ensure safe escaping."
            )

        # Parameter / placeholder parity (skip if already flagged as plural mismatch)
        if ref.call_node and (
            isinstance(val, str) or (is_plural_dict and ref.func_name == "translate_plural")
        ):
            has_star_kwargs = any(kw.arg is None for kw in ref.call_node.keywords)
            if not has_star_kwargs:
                passed_kwargs = {kw.arg for kw in ref.call_node.keywords if kw.arg}
                templates = (
                    [val]
                    if isinstance(val, str)
                    else [v for v in val.values() if isinstance(v, str)]
                )
                for tmpl in templates:
                    try:
                        placeholders = format_fields(tmpl)
                        if ref.func_name == "translate_plural":
                            # Count can be passed as keyword count= or positional arg 1
                            placeholders = placeholders - {"count"}
                        missing_kwargs = placeholders - passed_kwargs
                        if missing_kwargs:
                            issues.append(
                                f"Error [MISSING-KWARGS] {ref.file_rel}:{ref.line}: "
                                f'{ref.func_name}("{ref.key}") template requires kwargs '
                                f"{sorted(missing_kwargs)}, but passed {sorted(passed_kwargs)}."
                            )
                    except ValueError as exc:
                        issues.append(
                            f"Error [INVALID-FORMAT] {sources[ref.key]}: Catalog key '{ref.key}': {exc}"
                        )

    unique_issues = sorted(set(issues))
    return len(unique_issues), unique_issues
