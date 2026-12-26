"""Parse translation tool arguments and dispatch commands."""

from __future__ import annotations

import argparse

from .audit import cmd_audit, cmd_check_params, cmd_find_orphans, cmd_inventory, cmd_lint_hardcoded
from .catalog_commands import cmd_delete, cmd_get, cmd_merge, cmd_search, cmd_set
from .references import clear_code_refs_cache
from .report_commands import cmd_dashboard, cmd_pr_impact, cmd_status
from .review_commands import cmd_pending, cmd_review
from .sync_commands import cmd_rename, cmd_sync
from .validation import cmd_validate


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="i18n translation catalog tool")
    parser.add_argument("--file", "-f", help="Path to translation JSON catalog")
    subparsers = parser.add_subparsers(dest="subcommand", required=True)

    inventory = subparsers.add_parser(
        "inventory", help="List English messages and caller locations"
    )
    inventory.add_argument("--path", help="Source directory")
    inventory.add_argument(
        "--json", action="store_true", help="Emit a reproducible English baseline"
    )
    selection = inventory.add_mutually_exclusive_group()
    selection.add_argument(
        "--owner", help="app, legacy, generic, plugin:ID or workflow:ID (catalog or caller)"
    )
    selection.add_argument("--plugin", metavar="ID")
    selection.add_argument("--workflow", metavar="ID")

    p_get = subparsers.add_parser("get", help="Get a translation value or subtree")
    p_get.add_argument("key", help="Dot-separated key path (e.g. ui.common.btn_cancel)")

    p_set = subparsers.add_parser("set", help="Set or create a translation key")
    p_set.add_argument("key", help="Dot-separated key path")
    p_set.add_argument("value", help="String value or JSON string (with --json)")
    p_set.add_argument("--json", action="store_true", help="Parse value as JSON")

    p_merge = subparsers.add_parser("merge", help="Merge JSON dictionary into namespace")
    p_merge.add_argument(
        "namespace", nargs="?", default="", help="Target namespace (e.g. ui.offsite)"
    )
    p_merge.add_argument("data", help="JSON string or @file.json")

    p_del = subparsers.add_parser("delete", help="Delete a translation key")
    p_del.add_argument("key", help="Dot-separated key path")

    p_search = subparsers.add_parser("search", help="Search catalog keys and values")
    p_search.add_argument("query", help="Search string")
    p_search.add_argument("--scope", choices=["all", "keys", "values"], default="all")
    p_search.add_argument("--limit", type=int, default=25, help="Maximum results to display")

    p_pending = subparsers.add_parser(
        "pending",
        help="List missing and outdated translations grouped by owner",
    )
    p_pending.add_argument("locale", help="Locale code (e.g. de-DE)")
    p_pending.add_argument("--path", help="Source directory (default: src/dunamodmanager)")
    p_pending.add_argument("--docs", help="Docs directory containing terminology.yaml")
    p_pending.add_argument(
        "--component",
        choices=["app", "application", "legacy", "generic", "workflow", "game", "plugin", "help"],
        help="Filter by component",
    )
    pending_selection = p_pending.add_mutually_exclusive_group()
    pending_selection.add_argument("--owner", help="app, legacy, generic, plugin:ID or workflow:ID")
    pending_selection.add_argument("--plugin", metavar="ID")
    pending_selection.add_argument("--workflow", metavar="ID")
    p_pending.add_argument("--missing", action="store_true", help="Include only missing entries")
    p_pending.add_argument("--outdated", action="store_true", help="Include only outdated entries")
    p_pending.add_argument("--json", action="store_true", help="Emit pending items as JSON")

    p_review = subparsers.add_parser(
        "review",
        help="Interactively review translations, prepare review lists, or apply confirmations",
    )
    p_review.add_argument("locale", help="Locale code (e.g. de-DE)")
    p_review.add_argument("--path", help="Source directory (default: src/dunamodmanager)")
    p_review.add_argument("--docs", help="Docs directory containing terminology.yaml")
    p_review.add_argument(
        "--component",
        choices=["app", "application", "legacy", "generic", "workflow", "game", "plugin", "help"],
        help="Filter by component",
    )
    review_selection = p_review.add_mutually_exclusive_group()
    review_selection.add_argument("--owner", help="app, legacy, generic, plugin:ID or workflow:ID")
    review_selection.add_argument("--plugin", metavar="ID")
    review_selection.add_argument("--workflow", metavar="ID")
    p_review.add_argument("--missing", action="store_true", help="Include only missing entries")
    p_review.add_argument("--outdated", action="store_true", help="Include only outdated entries")
    review_mode = p_review.add_mutually_exclusive_group()
    review_mode.add_argument(
        "--prepare-review-list",
        metavar="FILE",
        help="Write a version-bound Markdown review checklist to FILE (or '-' for stdout)",
    )
    review_mode.add_argument(
        "--apply-confirmations",
        metavar="FILE",
        help="Apply checked confirmations from a Markdown checklist without editing catalogs",
    )
    review_mode.add_argument(
        "--reconcile-evidence",
        metavar="FILE",
        help="Reconcile persisted version-bound review evidence JSON into review metadata",
    )
    p_review.add_argument(
        "--actor-role",
        help="Repository role/association of the confirming reviewer (used with --apply-confirmations)",
    )

    p_rename = subparsers.add_parser(
        "rename",
        help="Rename or move an English key and record a migration declaration for CI",
    )
    p_rename.add_argument("old_key", help="Source key ([owner::]key, defaults to app)")
    p_rename.add_argument("new_key", help="Destination key ([owner::]key, defaults to app)")
    p_rename.add_argument("--path", help="Source directory (default: src/dunamodmanager)")
    p_rename.add_argument("--id", dest="move_id", help="Optional explicit migration ID")

    p_sync = subparsers.add_parser(
        "sync",
        help="Apply declared moves and prune deleted keys across all locales",
    )
    p_sync.add_argument("--path", help="Source directory (default: src/dunamodmanager)")
    p_sync.add_argument("--revision", help="Revision SHA/identifier to record in checkpoint")
    p_sync.add_argument(
        "--evidence",
        action="append",
        help="Persisted review evidence JSON file to reconcile during sync (repeatable)",
    )
    p_sync.add_argument("--dry-run", action="store_true", help="Compute sync plan without writing")
    p_sync.add_argument("--summary-file", help="Write Markdown synchronization summary to FILE")

    p_pr_impact = subparsers.add_parser(
        "pr-impact",
        help="Run read-only PR validation on the projected synchronized tree",
    )
    p_pr_impact.add_argument("--path", help="Source directory (default: src/dunamodmanager)")
    p_pr_impact.add_argument("--base-ref", help="Git ref for base English/locale comparison")
    p_pr_impact.add_argument("--output", help="Write Markdown PR impact report to FILE")

    p_dashboard = subparsers.add_parser(
        "dashboard",
        help="Render the translation progress dashboard Markdown",
    )
    p_dashboard.add_argument("--path", help="Source directory (default: src/dunamodmanager)")
    p_dashboard.add_argument("--revision", help="Analyzed git revision SHA")
    p_dashboard.add_argument("--refreshed-at", help="ISO-8601 UTC timestamp of this refresh")
    p_dashboard.add_argument(
        "--last-successful-refresh", help="ISO-8601 UTC timestamp of last successful refresh"
    )
    p_dashboard.add_argument(
        "--sync-status",
        choices=["ok", "pending", "failed", "stale"],
        default="ok",
        help="Current synchronization status",
    )
    p_dashboard.add_argument("--sync-detail", help="Optional status detail or diagnostic")
    p_dashboard.add_argument("--repo-url", help="Repository URL for review workflow links")
    p_dashboard.add_argument("--open-sync-pr-url", help="URL of open rolling sync PR, if any")
    p_dashboard.add_argument(
        "--details-dir", help="Write filterable HTML review reports for each locale"
    )
    p_dashboard.add_argument("--output", help="Write dashboard Markdown to FILE")

    p_val = subparsers.add_parser(
        "validate", help="Validate catalog syntax and check code references (or validate a locale)"
    )
    p_val.add_argument("locale", nargs="?", help="Optional locale code to validate (e.g. de-DE)")
    p_val.add_argument(
        "--path",
        help="Path to source directory to scan (default: src/dunamodmanager)",
    )
    p_val.add_argument(
        "--docs",
        help="Docs directory containing terminology.yaml and wiki/",
    )
    p_val.add_argument(
        "--component",
        choices=["app", "application", "legacy", "generic", "workflow", "game", "plugin", "help"],
        help="Filter locale validation by component",
    )
    val_selection = p_val.add_mutually_exclusive_group()
    val_selection.add_argument("--owner", help="app, legacy, generic, plugin:ID or workflow:ID")
    val_selection.add_argument("--plugin", metavar="ID")
    val_selection.add_argument("--workflow", metavar="ID")
    p_val.add_argument(
        "--check-code", action="store_true", default=True, help="Scan source code for missing keys"
    )
    p_val.add_argument("--no-check-code", dest="check_code", action="store_false")
    p_val.add_argument(
        "--strict", action="store_true", help="Treat dynamic expression warnings as errors"
    )
    p_val.add_argument(
        "--warn-dynamic",
        action="store_true",
        default=True,
        help="Display warnings for unresolvable dynamic expressions",
    )
    p_val.add_argument("--no-warn-dynamic", dest="warn_dynamic", action="store_false")

    p_params = subparsers.add_parser(
        "check-params",
        help="Verify translation contract, plural structure, and parameter parity",
    )
    p_params.add_argument(
        "--path",
        help="Path to source directory to scan (default: src/dunamodmanager)",
    )
    p_params.add_argument("--strict", action="store_true", help="Treat markup warnings as errors")

    p_lint = subparsers.add_parser(
        "lint-hardcoded",
        help="Scan GUI source code for untranslated hardcoded strings",
    )
    p_lint.add_argument(
        "--path",
        help="Path to GUI directory or file to scan (default: src/dunamodmanager/gui)",
    )
    p_lint.add_argument(
        "--strict",
        action="store_true",
        help="Exit with code 1 if hardcoded strings are found",
    )
    p_lint.add_argument(
        "--all",
        "-a",
        dest="show_all",
        action="store_true",
        help="Print all findings without truncation",
    )

    p_orphans = subparsers.add_parser(
        "find-orphans",
        help="Identify unused or dead keys in translation catalog",
    )
    p_orphans.add_argument(
        "--path",
        help="Path to source directory (default: src/dunamodmanager)",
    )
    p_orphans.add_argument(
        "--exclude-prefix",
        action="append",
        help="Additional key prefix to exclude from orphan reporting",
    )
    orphan_action = p_orphans.add_mutually_exclusive_group()
    orphan_action.add_argument(
        "--json",
        action="store_true",
        help="Output orphan keys as JSON array",
    )
    p_orphans.add_argument(
        "--prune-key",
        action="append",
        help="Reviewed orphan key to delete with --prune (repeat for multiple keys)",
    )
    orphan_action.add_argument(
        "--prune",
        action="store_true",
        help="Delete only explicit --prune-key selections after a complete source scan; keep backup",
    )
    p_orphans.add_argument(
        "--all",
        "-a",
        dest="show_all",
        action="store_true",
        help="Print all orphan keys without truncation",
    )

    p_status = subparsers.add_parser(
        "status",
        help="Report translation coverage and freshness per owner for locales",
    )
    p_status.add_argument(
        "locale", nargs="?", help="Locale code (e.g. de-DE) or path to JSON catalog"
    )
    p_status.add_argument(
        "--path",
        help="Path to source directory (default: src/dunamodmanager)",
    )
    p_status.add_argument(
        "--json",
        action="store_true",
        help="Emit per-owner coverage and freshness report as JSON",
    )
    status_selection = p_status.add_mutually_exclusive_group()
    status_selection.add_argument("--owner", help="app, legacy, generic, plugin:ID or workflow:ID")
    status_selection.add_argument("--plugin", metavar="ID")
    status_selection.add_argument("--workflow", metavar="ID")
    p_status.add_argument("--verbose", "-v", action="store_true", help="List keys needing review")
    p_status.add_argument(
        "--all",
        "-a",
        dest="show_all",
        action="store_true",
        help="Show verbose key lists without truncation",
    )

    p_audit = subparsers.add_parser(
        "audit",
        help="Run unified all-in-one i18n audit (validate, contracts, hardcoded linter, orphans)",
    )
    p_audit.add_argument(
        "--path",
        help="Path to source directory (default: src/dunamodmanager)",
    )
    p_audit.add_argument(
        "--strict",
        action="store_true",
        help="Treat warnings, hardcoded UI strings, and orphaned keys as errors (exit code 1)",
    )
    p_audit.add_argument(
        "--exclude-prefix",
        action="append",
        default=[],
        help="Prefixes to exclude from orphan checks (can be specified multiple times)",
    )
    p_audit.add_argument(
        "--all",
        "-a",
        dest="show_all",
        action="store_true",
        help="Print all orphan keys without truncation",
    )

    args = parser.parse_args(argv)
    clear_code_refs_cache()

    match args.subcommand:
        case "inventory":
            return cmd_inventory(args)
        case "pending":
            return cmd_pending(args)
        case "review":
            return cmd_review(args)
        case "rename":
            return cmd_rename(args)
        case "sync":
            return cmd_sync(args)
        case "pr-impact":
            return cmd_pr_impact(args)
        case "dashboard":
            return cmd_dashboard(args)
        case "get":
            return cmd_get(args)
        case "set":
            return cmd_set(args)
        case "merge":
            return cmd_merge(args)
        case "delete":
            return cmd_delete(args)
        case "search":
            return cmd_search(args)
        case "validate":
            return cmd_validate(args)
        case "check-params":
            return cmd_check_params(args)
        case "lint-hardcoded":
            return cmd_lint_hardcoded(args)
        case "find-orphans":
            return cmd_find_orphans(args)
        case "status":
            return cmd_status(args)
        case "audit":
            return cmd_audit(args)
        case _:
            parser.print_help()
            return 1
