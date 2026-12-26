"""Read-only PR impact analysis on projected synchronized trees and progress dashboard rendering."""

from __future__ import annotations

import shutil
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from html import escape
from pathlib import Path
from typing import Any

if __package__:
    from . import i18n_freshness as freshness
    from . import i18n_sync as sync
    from .i18n_review import PendingItem, format_message_value
else:
    import i18n_freshness as freshness
    import i18n_sync as sync
    from i18n_review import PendingItem, format_message_value

PR_IMPACT_MARKER = "<!-- dmm-i18n-pr-impact -->"
DASHBOARD_MARKER = "<!-- dmm-i18n-dashboard -->"


@dataclass(frozen=True)
class OwnerImpact:
    """Summary of English catalog changes for a single owner in a PR."""

    owner: str
    added: tuple[str, ...] = ()
    modified: tuple[str, ...] = ()
    removed: tuple[str, ...] = ()
    moved_out: tuple[sync.MoveDeclaration, ...] = ()
    moved_in: tuple[sync.MoveDeclaration, ...] = ()

    @property
    def has_changes(self) -> bool:
        return bool(self.added or self.modified or self.removed or self.moved_out or self.moved_in)


@dataclass(frozen=True)
class PRImpactReport:
    """Read-only PR impact report computed against the projected synchronized tree."""

    owners: tuple[OwnerImpact, ...]
    ambiguous_renames: tuple[tuple[tuple[str, str], tuple[str, str]], ...]
    projected_moves: tuple[str, ...]
    projected_pruned_keys: dict[str, list[str]]
    affected_locales: tuple[str, ...]
    sync_errors: tuple[str, ...]
    contract_errors: tuple[str, ...]
    quarantined_translations: tuple[str, ...]
    locale_reports: tuple[freshness.LocaleFreshnessReport, ...]

    @property
    def passed(self) -> bool:
        return not self.sync_errors and not self.contract_errors


@dataclass(frozen=True)
class ComponentTotals:
    """Aggregated coverage and freshness totals for one component group."""

    name: str
    total: int
    present: int
    current: int
    outdated: int
    missing: int
    obsolete: int = 0

    @property
    def coverage(self) -> float | None:
        return (self.present / self.total) if self.total > 0 else None

    @property
    def freshness(self) -> float | None:
        return (self.current / self.total) if self.total > 0 else None


@dataclass(frozen=True)
class DashboardData:
    """Structured state for the pinned GitHub translation progress dashboard."""

    analyzed_revision: str
    refreshed_at: str
    last_successful_refresh: str | None
    checkpoint_revision: str | None
    sync_status: str
    sync_detail: str | None
    repo_url: str | None
    open_sync_pr_url: str | None
    locale_reports: tuple[freshness.LocaleFreshnessReport, ...]
    help_totals_by_locale: Mapping[str, ComponentTotals]

    @property
    def is_stale(self) -> bool:
        # A successful no-op intentionally leaves the checkpoint behind HEAD.
        return self.sync_status in {"pending", "failed", "stale"}


def summarize_english_diff(
    base_english: Mapping[str, Mapping[str, Any]],
    head_english: Mapping[str, Mapping[str, Any]],
    declared_moves: Sequence[sync.MoveDeclaration],
) -> tuple[tuple[OwnerImpact, ...], tuple[tuple[tuple[str, str], tuple[str, str]], ...]]:
    """Summarize added, modified, moved, and removed English keys per owner."""
    moved_out_by_owner: dict[str, list[sync.MoveDeclaration]] = {}
    moved_in_by_owner: dict[str, list[sync.MoveDeclaration]] = {}
    moved_sources = {(m.from_owner, m.from_key) for m in declared_moves}
    moved_targets = {(m.to_owner, m.to_key) for m in declared_moves}

    for move in declared_moves:
        moved_out_by_owner.setdefault(move.from_owner, []).append(move)
        moved_in_by_owner.setdefault(move.to_owner, []).append(move)

    impacts: list[OwnerImpact] = []
    all_owners = sorted(
        set(base_english) | set(head_english) | set(moved_out_by_owner) | set(moved_in_by_owner)
    )
    for owner in all_owners:
        base_map = base_english.get(owner, {})
        head_map = head_english.get(owner, {})
        added = tuple(
            sorted(k for k in set(head_map) - set(base_map) if (owner, k) not in moved_targets)
        )
        removed = tuple(
            sorted(k for k in set(base_map) - set(head_map) if (owner, k) not in moved_sources)
        )
        modified_list: list[str] = []
        for key in sorted(set(base_map) & set(head_map)):
            try:
                if freshness.message_fingerprint(base_map[key]) != freshness.message_fingerprint(
                    head_map[key]
                ):
                    modified_list.append(key)
            except ValueError:
                modified_list.append(key)
        impact = OwnerImpact(
            owner=owner,
            added=added,
            modified=tuple(modified_list),
            removed=removed,
            moved_out=tuple(moved_out_by_owner.get(owner, ())),
            moved_in=tuple(moved_in_by_owner.get(owner, ())),
        )
        if impact.has_changes:
            impacts.append(impact)

    ambiguous = tuple(sync.detect_ambiguous_renames(base_english, head_english, declared_moves))
    return tuple(impacts), ambiguous


def analyze_pr_impact(
    *,
    owner_masters: Mapping[str, Path],
    default_catalog: Path,
    locales: Sequence[str],
    base_english: Mapping[str, Mapping[str, Any]],
    base_locales: Mapping[str, Mapping[str, Mapping[str, Any]]] | None,
    load_catalog_fn: Callable[[Path], dict[str, Any]],
    flatten_catalog_fn: Callable[..., list[tuple[str, Any]]],
    contract_error_fn: Callable[[Any, Any], str | None],
    invariant_keys_by_owner: Mapping[str, frozenset[str]] | None = None,
) -> PRImpactReport:
    """Validate proposed changes on a read-only projected synchronized copy of the catalogs."""
    sync_errors: list[str] = []
    contract_errors: list[str] = []
    quarantined: list[str] = []

    head_english: dict[str, dict[str, Any]] = {}
    all_moves: tuple[sync.MoveDeclaration, ...] = ()
    for owner, master in sorted(owner_masters.items()):
        try:
            head_english[owner] = dict(flatten_catalog_fn(load_catalog_fn(master)))
        except (OSError, ValueError) as exc:
            sync_errors.append(f"English catalog error for '{owner}' ({master}): {exc}")
            head_english[owner] = {}

    try:
        manifest = sync.load_migrations(sync.migrations_path(default_catalog))
        all_moves = manifest.moves
        checkpoint = sync.load_checkpoint(sync.checkpoint_path(default_catalog))
        missing = (
            set(base_english)
            - {o for o, m in owner_masters.items() if m.is_file()}
            - set(manifest.retired_owners)
        )
        if missing:
            raise sync.SyncError(f"Undeclared owner removal: {sorted(missing)}")
        applied_ids = set(checkpoint.applied_move_ids)
        pending_moves = [m for m in manifest.moves if m.move_id not in applied_ids]
    except sync.SyncError as exc:
        sync_errors.append(str(exc))
        pending_moves = []

    impacts, ambiguous = summarize_english_diff(base_english, head_english, pending_moves)

    # Project synchronization inside a temporary directory so the working tree stays read-only.
    projected_moves: tuple[str, ...] = ()
    projected_pruned: dict[str, list[str]] = {}
    affected_locales: tuple[str, ...] = ()
    locale_reports: list[freshness.LocaleFreshnessReport] = []

    if not sync_errors:
        with tempfile.TemporaryDirectory(prefix="dmm-i18n-project-") as tmp_str:
            tmp_root = Path(tmp_str)
            proj_masters: dict[str, Path] = {}
            for idx, (owner, master) in enumerate(sorted(owner_masters.items())):
                owner_dir = tmp_root / f"owner_{idx}"
                if master.parent.resolve() != master.parent.absolute() or any(
                    p.is_symlink() for p in master.parent.rglob("*")
                ):
                    raise ValueError(f"Symlinked catalog tree: {master.parent}")
                shutil.copytree(master.parent, owner_dir, symlinks=True)
                proj_masters[owner] = owner_dir / master.name

            proj_default = proj_masters.get("app")
            if proj_default is None:
                proj_default = tmp_root / "default" / default_catalog.name
                proj_default.parent.mkdir(parents=True, exist_ok=True)
                if default_catalog.is_file():
                    shutil.copyfile(default_catalog, proj_default)
                src_sync_dir = sync.sync_dir(default_catalog)
                if src_sync_dir.is_dir():
                    shutil.copytree(src_sync_dir, sync.sync_dir(proj_default), symlinks=True)

            try:
                sync_res = sync.synchronize_locales(
                    owner_masters=proj_masters,
                    default_catalog=proj_default,
                    locales=locales,
                    load_catalog_fn=load_catalog_fn,
                    flatten_catalog_fn=flatten_catalog_fn,
                    dry_run=False,
                )
                projected_moves = sync_res.applied_moves
                projected_pruned = sync_res.pruned_keys
                affected_locales = sync_res.affected_locales
                # Projection must not hide an invalid new translation just because
                # synchronization would delete it.
                if base_locales is not None:
                    for locale, keys in projected_pruned.items():
                        originals: dict[str, dict[str, Any]] = {}
                        for qualified in keys:
                            owner, key = qualified.split("::", 1)
                            before = base_locales.get(locale, {}).get(owner, {})
                            path = owner_masters[owner].with_name(f"{locale}.json")
                            if owner not in originals:
                                originals[owner] = dict(flatten_catalog_fn(load_catalog_fn(path)))
                            submitted = originals[owner]
                            if key not in before or before[key] != submitted.get(key):
                                contract_errors.append(
                                    f"{locale} {qualified}: key absent from English catalog"
                                )
            except sync.SyncError as exc:
                sync_errors.append(str(exc))

            if not sync_errors:
                for locale in sorted(set(locales)):
                    owner_reports: list[freshness.OwnerFreshnessReport] = []
                    for owner, proj_master in sorted(proj_masters.items()):
                        en_entries = head_english.get(owner, {})
                        proj_loc = proj_master.parent / f"{locale}.json"
                        loc_entries = (
                            dict(
                                flatten_catalog_fn(
                                    load_catalog_fn(proj_loc), master_keys=set(en_entries)
                                )
                            )
                            if proj_loc.is_file()
                            else {}
                        )
                        proj_meta = freshness.metadata_path(proj_master, locale)
                        records = freshness.load_review_metadata(
                            proj_meta, expected_locale=locale, expected_owner=owner
                        )

                        # Validate translation contracts on the projected synchronized tree.
                        for key, tr_val in sorted(loc_entries.items()):
                            if key not in en_entries:
                                contract_errors.append(
                                    f"{locale} {owner}::{key}: key absent from English catalog"
                                )
                                continue
                            problem = contract_error_fn(en_entries[key], tr_val)
                            if problem is None:
                                continue
                            # Distinguish newly submitted incompatible translations (reject)
                            # from untouched existing translations broken by an English contract change (quarantine).
                            origin_owner, origin_key = owner, key
                            # A bot PR already includes the checkpoint for the moves it
                            # applied. Walk back only until a base translation is found.
                            baseline = (base_locales or {}).get(locale, {})
                            for move in reversed(all_moves):
                                if origin_key in baseline.get(origin_owner, {}):
                                    break
                                if (move.to_owner, move.to_key) == (origin_owner, origin_key):
                                    origin_owner, origin_key = move.from_owner, move.from_key
                            previous = baseline.get(origin_owner, {}).get(origin_key)
                            if previous == tr_val and previous is not None:
                                quarantined.append(
                                    f"{locale} {owner}::{key}: quarantined after English contract change ({problem})"
                                )
                            else:
                                contract_errors.append(f"{locale} {owner}::{key}: {problem}")

                        invariants = (
                            invariant_keys_by_owner.get(owner, frozenset())
                            if invariant_keys_by_owner is not None
                            else frozenset()
                        )
                        owner_reports.append(
                            freshness.evaluate_owner_freshness(
                                owner,
                                english_file=owner_masters[owner],
                                locale_file=owner_masters[owner].parent / f"{locale}.json",
                                metadata_file=freshness.metadata_path(owner_masters[owner], locale),
                                english_entries=en_entries,
                                locale_entries=loc_entries,
                                review_records=records,
                                invariant_keys=invariants,
                            )
                        )
                    locale_reports.append(
                        freshness.LocaleFreshnessReport(locale=locale, owners=tuple(owner_reports))
                    )

    return PRImpactReport(
        owners=impacts,
        ambiguous_renames=ambiguous,
        projected_moves=projected_moves,
        projected_pruned_keys=projected_pruned,
        affected_locales=affected_locales,
        sync_errors=tuple(sync_errors),
        contract_errors=tuple(contract_errors),
        quarantined_translations=tuple(quarantined),
        locale_reports=tuple(locale_reports),
    )


def render_pr_impact_markdown(report: PRImpactReport) -> str:
    """Render a concise Markdown PR impact report separating errors from incomplete locales."""
    status_label = "PASSED" if report.passed else "FAILED"
    lines = [
        PR_IMPACT_MARKER,
        f"## Localization PR Impact ({status_label})",
        "",
    ]

    if report.owners:
        lines.extend(
            [
                "### English Changes by Owner",
                "",
                "| Owner | Added | Modified | Moved | Removed |",
                "| --- | ---: | ---: | ---: | ---: |",
            ]
        )
        for item in report.owners:
            moved_count = len(item.moved_in) + len(item.moved_out)
            lines.append(
                f"| `{item.owner}` | {len(item.added)} | {len(item.modified)} | "
                f"{moved_count} | {len(item.removed)} |"
            )
        lines.append("")

        deletions = [f"`{item.owner}::{key}`" for item in report.owners for key in item.removed]
        if deletions:
            lines.append("### Source Deletions")
            lines.append("")
            for deleted in deletions:
                lines.append(f"- {deleted}")
            lines.append("")
    else:
        lines.append("No English catalog changes detected.\n")

    if report.ambiguous_renames:
        lines.append("### Ambiguous Simultaneous Removals and Additions")
        lines.append("")
        lines.append(
            "Matching English text was removed and added without a move declaration. "
            "Declare an explicit move with `just tr rename` if identity should be preserved:"
        )
        lines.append("")
        for (src_owner, src_key), (dst_owner, dst_key) in report.ambiguous_renames:
            lines.append(f"- `{src_owner}::{src_key}` -> `{dst_owner}::{dst_key}`")
        lines.append("")

    if report.projected_moves or report.projected_pruned_keys:
        lines.append("### Projected CI Synchronization")
        lines.append("")
        lines.append(f"- Declared moves to apply: `{len(report.projected_moves)}`")
        lines.append(
            f"- Obsolete locale entries to prune: `{sum(len(v) for v in report.projected_pruned_keys.values())}`"
        )
        lines.append(f"- Affected locales: `{', '.join(report.affected_locales) or 'none'}`")
        lines.append("")

    if report.sync_errors or report.contract_errors:
        lines.append("### Validation Errors (Blocking)")
        lines.append("")
        for err in (*report.sync_errors, *report.contract_errors):
            lines.append(f"- {err}")
        lines.append("")

    if report.quarantined_translations:
        lines.append("### Quarantined Translations (Needs Review)")
        lines.append("")
        for item in report.quarantined_translations:
            lines.append(f"- {item}")
        lines.append("")

    if report.locale_reports:
        lines.append("### Incomplete & Outdated Locales (Informational)")
        lines.append("")
        lines.append("| Locale | Coverage | Freshness | Missing | Outdated |")
        lines.append("| --- | ---: | ---: | ---: | ---: |")
        for loc in report.locale_reports:
            lines.append(
                f"| `{loc.locale}` | {freshness.format_percentage(loc.coverage)} | "
                f"{freshness.format_percentage(loc.freshness)} | {loc.missing} | {loc.outdated} |"
            )
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def _aggregate_component(
    name: str, owners: Sequence[freshness.OwnerFreshnessReport]
) -> ComponentTotals:
    return ComponentTotals(
        name=name,
        total=sum(o.english_total for o in owners),
        present=sum(o.present for o in owners),
        current=sum(o.current for o in owners),
        outdated=sum(o.outdated for o in owners),
        missing=sum(o.missing for o in owners),
        obsolete=sum(o.obsolete for o in owners),
    )


def summarize_locale_components(
    report: freshness.LocaleFreshnessReport,
    *,
    help_totals: ComponentTotals | None = None,
) -> dict[str, ComponentTotals]:
    """Split a locale freshness report into application, plugin, and Help component totals."""
    app_owners = [o for o in report.owners if o.owner == "app"]
    plugin_owners = [o for o in report.owners if o.owner != "app"]
    return {
        "application": _aggregate_component("Application", app_owners),
        "plugins": _aggregate_component("Plugins", plugin_owners),
        "help": help_totals
        if help_totals is not None
        else ComponentTotals(name="Help", total=0, present=0, current=0, outdated=0, missing=0),
    }


def render_dashboard_markdown(data: DashboardData) -> str:
    """Render the pinned GitHub translation progress dashboard Markdown."""
    status_display = {
        "ok": "Up to date",
        "pending": "Pending synchronization",
        "failed": "Synchronization failed",
        "stale": "Stale report",
    }.get(data.sync_status, data.sync_status)

    lines = [
        DASHBOARD_MARKER,
        "# Translation Progress Dashboard",
        "",
        f"- **Analyzed revision**: `{data.analyzed_revision}`",
        f"- **Checkpoint revision**: `{data.checkpoint_revision or 'none'}`",
        f"- **Refreshed at**: `{data.refreshed_at}`",
        f"- **Last successful refresh**: `{data.last_successful_refresh or 'none'}`",
        f"- **Sync status**: **{status_display}**",
    ]
    if data.is_stale:
        lines.append("- **Notice**: Report reflects pending, failed, or un-synchronized changes.")
    if data.sync_detail:
        lines.append(f"- **Details**: {data.sync_detail}")
    if data.open_sync_pr_url:
        lines.append(f"- **Rolling sync PR**: {data.open_sync_pr_url}")
    if data.repo_url:
        base = data.repo_url.rstrip("/")
        lines.append(
            f"- **Review workflow**: [Run Translation Review]({base}/actions/workflows/i18n-review.yml)"
        )
    lines.append("")

    if not data.locale_reports:
        lines.append("No community locale catalogs are currently tracked.")
        lines.append("")
        return "\n".join(lines)

    lines.extend(
        [
            "## Per-Locale Progress",
            "",
            "| Locale | Component | Coverage | Freshness | Current | Outdated | Missing | Obsolete |",
            "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    for report in data.locale_reports:
        components = summarize_locale_components(
            report, help_totals=data.help_totals_by_locale.get(report.locale)
        )
        for comp in (components["application"], components["plugins"], components["help"]):
            lines.append(
                f"| `{report.locale}` | {comp.name} | "
                f"{freshness.format_percentage(comp.coverage)} ({comp.present}/{comp.total}) | "
                f"{freshness.format_percentage(comp.freshness)} ({comp.current}/{comp.total}) | "
                f"{comp.current} | {comp.outdated} | {comp.missing} | {comp.obsolete} |"
            )
    lines.append("")
    lines.extend(
        [
            "## Review Actions",
            "",
            "Run locally with:",
            "- `just tr pending <locale>` — list missing and outdated entries with usage and terminology",
            "- `just tr review <locale>` — edit or accept unchanged wording",
            "- `just tr validate <locale>` — validate a partial locale locally",
            "",
        ]
    )
    return "\n".join(lines)


def render_locale_details(locale: str, items: Sequence[PendingItem]) -> str:
    """Standalone, searchable report. Keep all catalog data in escaped text nodes."""
    rows = []
    for item in items:
        scope = "--component help" if item.owner == "help" else f"--owner {item.owner}"
        fields = (
            item.state.value,
            item.owner,
            item.key,
            item.locale_file,
            item.reviewed_english,
            item.english,
            item.translation,
            f"just tr review {locale} {scope}",
        )
        rows.append(
            "<tr>"
            + "".join(
                "<td>" + escape(format_message_value(value)) + "</td>"
                if value is not None
                else "<td></td>"
                for value in fields
            )
            + "</tr>"
        )
    title = escape(locale) + " translation review"
    return f"""<!doctype html><meta charset="utf-8"><title>{title}</title>
<style>body{{font:1rem system-ui;margin:2rem;color-scheme:light dark}}
td,th{{text-align:left;vertical-align:top;padding:.6rem;white-space:pre-wrap;overflow-wrap:anywhere;border-bottom:1px solid #aaa}}
thead{{position:sticky;top:0;background:Canvas}}</style>
<h1>{title}</h1>
<label>Filter by status, owner, file or text <input type="search"></label>
<table><thead><tr><th>Status<th>Owner<th>Key<th>File<th>Reviewed English<th>Current English<th>Translation<th>Review command</tr></thead>
<tbody>{"".join(rows)}</tbody></table>
<script>
document.querySelector('input').oninput = function() {{
  const filter = this.value.toLowerCase();
  for (const row of document.querySelectorAll('tbody tr'))
    row.hidden = !row.textContent.toLowerCase().includes(filter);
}};
</script>"""
