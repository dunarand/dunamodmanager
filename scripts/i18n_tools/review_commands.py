"""Build review queues and apply translator decisions."""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path
from typing import Any

from dunamodmanager.core.message_contracts import translation_contract_error

from . import catalog as catalogs
from . import freshness
from .coverage import evaluate_locale_freshness, validate_community_locale
from .freshness import (
    FreshnessState,
    ReviewApproval,
    ReviewRecord,
    load_review_evidence,
    message_fingerprint,
    metadata_path,
    reconcile_approvals,
    save_review_metadata,
    validate_locale_code,
)
from .references import CodeReference, display_path, extract_code_references, usage_by_key
from .review import (
    PendingItem,
    apply_review_confirmations,
    find_relevant_terms,
    load_locale_terminology,
    load_terminology_registry,
    parse_review_confirmations,
    render_pending_report,
    render_review_preview,
    run_interactive_review,
)
from .sync import write_bytes_atomic


def help_queue(wiki: Path, locale: str) -> list[PendingItem]:
    from dunamodmanager.core.services.wiki_docs_service import GENERATED_PAGE_IDS, WikiDocsService

    validate_locale_code(locale)
    folder = wiki / "locales" / locale
    if folder.resolve() != wiki.resolve() / "locales" / locale:
        raise ValueError("Unsafe Help locale path")
    if folder.exists():
        for report in WikiDocsService.validate_localized_wiki(wiki, locale=locale):
            if report.errors:
                raise ValueError("\n".join(report.errors))
    manifest = catalogs.load_catalog(folder / "manifest.json")
    items = []
    for source in sorted(wiki.glob("*.md")):
        key = source.stem
        if key.startswith(("_", ".")) or key in GENERATED_PAGE_IDS:
            continue
        target = folder / source.name
        if source.is_symlink() or target.is_symlink():
            raise ValueError(f"Unsafe Help page: {key}")
        entry = manifest.get("pages", {}).get(key, {})
        english = source.read_text(encoding="utf-8")
        translated = target.read_text(encoding="utf-8") if target.is_file() else None
        if entry.get("withdrawn") or (
            translated and entry.get("english_sha256") == WikiDocsService.english_digest(source)
        ):
            continue
        reviewed = entry.get("reviewed_english")
        if not isinstance(reviewed, str) or hashlib.sha256(
            reviewed.encode()
        ).hexdigest() != entry.get("english_sha256"):
            reviewed = None
        items.append(
            PendingItem(
                owner="help",
                key=key,
                state=FreshnessState.MISSING if translated is None else FreshnessState.OUTDATED,
                reason=None,
                english_file=str(source),
                locale_file=str(target),
                english=english,
                reviewed_english=reviewed,
                translation=translated,
                source_fingerprint=message_fingerprint(english),
                translation_fingerprint=message_fingerprint(translated)
                if translated is not None
                else None,
                usage=(),
                terms=(),
            )
        )
    return items


def _save_help_review(item: PendingItem, locale: str, text: str) -> None:
    from dunamodmanager.core.services.wiki_docs_service import WikiDocsService

    target = Path(item.locale_file)
    source = Path(item.english_file)
    folder = target.parent
    if (
        folder.resolve() != source.parent.resolve() / "locales" / locale
        or target.is_symlink()
        or source.is_symlink()
    ):
        raise ValueError("Unsafe Help path")
    if (
        source.read_text(encoding="utf-8") != item.english
        or (target.read_text(encoding="utf-8") if target.exists() else None) != item.translation
    ):
        raise ValueError("Help content changed during review")
    manifest_path = folder / "manifest.json"
    if manifest_path.is_symlink():
        raise ValueError("Unsafe Help manifest")
    manifest = catalogs.load_catalog(manifest_path) or {"version": 1, "locale": locale, "pages": {}}
    entry = manifest["pages"].setdefault(item.key, {})
    entry.update(
        english_sha256=WikiDocsService.english_digest(source), reviewed_english=item.english
    )
    previous = target.read_bytes() if target.exists() else None
    if text != item.translation:
        write_bytes_atomic(target, text.encode())
    try:
        for report in WikiDocsService.validate_localized_wiki(source.parent, locale=locale):
            if report.errors:
                raise ValueError("\n".join(report.errors))
        catalogs.save_catalog_atomic(manifest_path, manifest)
    except ValueError, OSError:
        if previous is None:
            target.unlink(missing_ok=True)
        elif text != item.translation:
            write_bytes_atomic(target, previous)
        raise


def collect_pending_items(
    src_dir: Path,
    locale: str,
    *,
    docs_dir: Path | None = None,
    catalog_paths: tuple[Path, ...] | None = None,
    component: str | None = None,
    owner_filter: str | None = None,
    plugin: str | None = None,
    workflow: str | None = None,
    missing_only: bool = False,
    outdated_only: bool = False,
) -> list[PendingItem]:
    """Collect missing and/or outdated translation items with usage and terminology context."""
    if component == "help":
        return [
            item
            for item in help_queue((docs_dir or catalogs.ROOT / "docs") / "wiki", locale)
            if missing_only == outdated_only
            or (item.state == FreshnessState.MISSING) == missing_only
        ]
    paths = (
        catalog_paths if catalog_paths is not None else catalogs.read_catalog_paths(None, src_dir)
    )
    report = evaluate_locale_freshness(
        src_dir,
        locale,
        catalog_paths=paths,
        component=component,
        owner_filter=owner_filter,
        plugin=plugin,
        workflow=workflow,
    )
    all_entries, _ = catalogs.catalog_entries_and_sources(paths)
    usage_map: dict[str, list[CodeReference]] = {}
    if src_dir.is_dir():
        refs = extract_code_references(src_dir, set(all_entries))
        usage_map = usage_by_key(refs, set(all_entries))
    resolved_docs = docs_dir if docs_dir is not None else catalogs.ROOT / "docs"
    registry = load_terminology_registry(resolved_docs)
    locale_terminology = load_locale_terminology(resolved_docs, locale, registry)

    wanted_states: set[FreshnessState]
    if missing_only and not outdated_only:
        wanted_states = {FreshnessState.MISSING}
    elif outdated_only and not missing_only:
        wanted_states = {FreshnessState.OUTDATED}
    else:
        wanted_states = {FreshnessState.MISSING, FreshnessState.OUTDATED}

    items: list[PendingItem] = []
    for owner_report in report.owners:
        prefix = catalogs.catalog_prefix(owner_report.english_file)
        for entry in owner_report.entries:
            if (
                entry.state not in wanted_states
                or entry.english is None
                or entry.source_fingerprint is None
            ):
                continue
            calls = usage_map.get(prefix + entry.key, [])
            usage_rows = tuple(
                {
                    "owner": call.owner,
                    "file": display_path(Path(call.file_rel)),
                    "line": call.line,
                    "context": call.context or call.func_name,
                    "kind": call.ref_type,
                }
                for call in calls
            )
            terms = find_relevant_terms(
                entry.english, registry, locale_terminology=locale_terminology
            )
            items.append(
                PendingItem(
                    owner=owner_report.owner,
                    key=entry.key,
                    state=entry.state,
                    reason=entry.reason,
                    english_file=display_path(owner_report.english_file),
                    locale_file=display_path(owner_report.locale_file),
                    english=entry.english,
                    reviewed_english=entry.reviewed_english,
                    translation=entry.translation,
                    source_fingerprint=entry.source_fingerprint,
                    translation_fingerprint=entry.translation_fingerprint,
                    usage=usage_rows,
                    terms=terms,
                )
            )
    return items


def cmd_pending(args: argparse.Namespace) -> int:
    """List missing and outdated translations grouped by owner with usage and terminology."""
    src_dir = Path(args.path) if getattr(args, "path", None) else catalogs.SRC_DIR
    docs_dir = (
        Path(args.docs)
        if getattr(args, "docs", None)
        else (catalogs.ROOT if src_dir == catalogs.SRC_DIR else src_dir.parent) / "docs"
    )
    try:
        locale = validate_community_locale(args.locale)
        catalog_paths = catalogs.read_catalog_paths(args.file, src_dir)
        items = collect_pending_items(
            src_dir,
            locale,
            docs_dir=docs_dir,
            catalog_paths=catalog_paths,
            component=getattr(args, "component", None),
            owner_filter=getattr(args, "owner", None),
            plugin=getattr(args, "plugin", None),
            workflow=getattr(args, "workflow", None),
            missing_only=getattr(args, "missing", False),
            outdated_only=getattr(args, "outdated", False),
        )
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(exc, file=sys.stderr)
        return 1

    if getattr(args, "json", False):
        payload = {
            "locale": locale,
            "count": len(items),
            "missing": sum(1 for item in items if item.state is FreshnessState.MISSING),
            "outdated": sum(1 for item in items if item.state is FreshnessState.OUTDATED),
            "items": [item.to_dict() for item in items],
        }
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return 0

    print(render_pending_report(locale, items))
    return 0


def cmd_review(
    args: argparse.Namespace,
    *,
    input_fn: Any = None,
    output_fn: Any = None,
) -> int:
    """Interactive translation review, preview generation, and version-bound confirmation."""
    src_dir = Path(args.path) if getattr(args, "path", None) else catalogs.SRC_DIR
    docs_dir = (
        Path(args.docs)
        if getattr(args, "docs", None)
        else (catalogs.ROOT if src_dir == catalogs.SRC_DIR else src_dir.parent) / "docs"
    )
    try:
        locale = validate_community_locale(args.locale)
        catalog_paths = catalogs.read_catalog_paths(args.file, src_dir)
    except (OSError, ValueError) as exc:
        print(exc, file=sys.stderr)
        return 1

    owner_masters = {catalogs.catalog_owner(path): path for path in catalog_paths}

    # Mode 1: Prepare human-readable, version-bound review checklist for PRs / GitHub.
    prepare_path = getattr(args, "prepare_review_list", None)
    if prepare_path is not None:
        try:
            items = collect_pending_items(
                src_dir,
                locale,
                docs_dir=docs_dir,
                catalog_paths=catalog_paths,
                component=getattr(args, "component", None),
                owner_filter=getattr(args, "owner", None),
                plugin=getattr(args, "plugin", None),
                workflow=getattr(args, "workflow", None),
                missing_only=getattr(args, "missing", False),
                outdated_only=getattr(args, "outdated", False),
            )
            preview = render_review_preview(locale, items)
            if prepare_path == "-":
                print(preview, end="")
            else:
                out_file = Path(prepare_path)
                out_file.parent.mkdir(parents=True, exist_ok=True)
                out_file.write_text(preview, encoding="utf-8")
                print(f"✓ Wrote review checklist to {out_file}")
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            print(exc, file=sys.stderr)
            return 1
        return 0

    # Mode 2: Apply authorized version-bound confirmations without editing locale files.
    confirmations_path = getattr(args, "apply_confirmations", None)
    if confirmations_path is not None:
        try:
            raw_md = Path(confirmations_path).read_text(encoding="utf-8")
            parsed_locale, confirmations = parse_review_confirmations(raw_md)
            if parsed_locale is None:
                print(
                    "Confirmation list is missing the required "
                    "'<!-- dmm-i18n-review: locale=... -->' header.",
                    file=sys.stderr,
                )
                return 1
            if parsed_locale != locale:
                print(
                    f"Confirmation list locale '{parsed_locale}' does not match '{locale}'",
                    file=sys.stderr,
                )
                return 1
            owner_english: dict[str, dict[str, Any]] = {}
            owner_locale: dict[str, dict[str, Any]] = {}
            owner_records: dict[str, dict[str, ReviewRecord]] = {}
            for owner, master in owner_masters.items():
                en_entries = dict(catalogs.flatten_catalog(catalogs.load_catalog(master)))
                owner_english[owner] = en_entries
                loc_file = master.parent / f"{locale}.json"
                owner_locale[owner] = (
                    dict(
                        catalogs.flatten_catalog(
                            catalogs.load_catalog(loc_file), master_keys=set(en_entries)
                        )
                    )
                    if loc_file.is_file()
                    else {}
                )
                owner_records[owner] = freshness.load_review_metadata(
                    metadata_path(master, locale), expected_locale=locale, expected_owner=owner
                )

            help_items = {}
            if any(c.owner == "help" for c in confirmations):
                help_items = {i.key: i for i in help_queue(docs_dir / "wiki", locale)}
                owner_english["help"] = {k: i.english for k, i in help_items.items()}
                owner_locale["help"] = {
                    k: i.translation for k, i in help_items.items() if i.translation is not None
                }
                owner_records["help"] = {}
            updated_records, results = apply_review_confirmations(
                locale=locale,
                confirmations=confirmations,
                actor_role=getattr(args, "actor_role", None),
                owner_english=owner_english,
                owner_locale=owner_locale,
                owner_records=owner_records,
                validate_translation=lambda _o, _k, en, tr: (
                    None if _o == "help" else translation_contract_error(en, tr)
                ),
            )
            for result in results:
                if result.accepted and result.owner == "help":
                    page = help_items[result.key]
                    _save_help_review(page, locale, str(page.translation))
            for owner, master in owner_masters.items():
                if updated_records.get(owner, {}) != owner_records.get(owner, {}):
                    save_review_metadata(
                        metadata_path(master, locale),
                        locale=locale,
                        owner=owner,
                        records=updated_records[owner],
                    )
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            print(exc, file=sys.stderr)
            return 1

        accepted_count = sum(1 for r in results if r.accepted)
        rejected = [r for r in results if not r.accepted]
        print(
            f"Confirmations processed for {locale}: {accepted_count} accepted, {len(rejected)} rejected."
        )
        for rej in rejected:
            print(f"  ✗ {rej.owner}::{rej.key} [{rej.status}]: {rej.detail}", file=sys.stderr)
        return 1 if rejected else 0

    # Mode 3: Reconcile persisted review evidence (e.g. from PR translation edits).
    evidence_path = getattr(args, "reconcile_evidence", None)
    if evidence_path is not None:
        try:
            ev_locale, approvals = load_review_evidence(Path(evidence_path))
            if ev_locale != locale:
                print(
                    f"Evidence locale '{ev_locale}' does not match '{locale}'",
                    file=sys.stderr,
                )
                return 1
            total_outcomes = []
            for owner, master in owner_masters.items():
                en_entries = dict(catalogs.flatten_catalog(catalogs.load_catalog(master)))
                loc_file = master.parent / f"{locale}.json"
                loc_entries = (
                    dict(
                        catalogs.flatten_catalog(
                            catalogs.load_catalog(loc_file), master_keys=set(en_entries)
                        )
                    )
                    if loc_file.is_file()
                    else {}
                )
                meta_file = metadata_path(master, locale)
                existing = freshness.load_review_metadata(
                    meta_file, expected_locale=locale, expected_owner=owner
                )
                updated, outcomes = reconcile_approvals(
                    owner,
                    english_entries=en_entries,
                    locale_entries=loc_entries,
                    existing_records=existing,
                    approvals=approvals,
                )
                if updated != existing:
                    save_review_metadata(meta_file, locale=locale, owner=owner, records=updated)
                total_outcomes.extend(outcomes)
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            print(exc, file=sys.stderr)
            return 1

        print(f"Reconciled {len(total_outcomes)} approval(s) for {locale}.")
        for outcome in total_outcomes:
            print(f"  - {outcome.owner}::{outcome.key}: {outcome.status.value} ({outcome.detail})")
        return 0

    # Mode 4: Interactive CLI review.
    try:
        items = collect_pending_items(
            src_dir,
            locale,
            docs_dir=docs_dir,
            catalog_paths=catalog_paths,
            component=getattr(args, "component", None),
            owner_filter=getattr(args, "owner", None),
            plugin=getattr(args, "plugin", None),
            workflow=getattr(args, "workflow", None),
            missing_only=getattr(args, "missing", False),
            outdated_only=getattr(args, "outdated", False),
        )
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(exc, file=sys.stderr)
        return 1

    out = output_fn if output_fn is not None else print
    inp = input_fn if input_fn is not None else input

    if not items:
        out(f"No pending translations for {locale}.")
        return 0

    def _record_owner_approval(
        item: PendingItem, translation_value: str | dict[str, str], *, write_catalog: bool
    ) -> str | None:
        if item.owner == "help":
            try:
                _save_help_review(item, locale, str(translation_value))
            except (OSError, ValueError) as exc:
                return str(exc)
            return None
        err = translation_contract_error(item.english, translation_value)
        if err is not None:
            return err
        master = owner_masters[item.owner]
        en_entries = dict(catalogs.flatten_catalog(catalogs.load_catalog(master)))
        loc_file = master.parent / f"{locale}.json"
        meta_file = metadata_path(master, locale)
        try:
            existing = freshness.load_review_metadata(
                meta_file, expected_locale=locale, expected_owner=item.owner
            )
        except ValueError as exc:
            return f"Failed to load review metadata ({meta_file}): {exc}"
        if write_catalog:
            loc_data = catalogs.load_catalog(loc_file) if loc_file.is_file() else {}
            catalogs.set_nested(loc_data, item.key, translation_value)
            catalogs.save_catalog_atomic(loc_file, loc_data)
        loc_entries = (
            dict(
                catalogs.flatten_catalog(
                    catalogs.load_catalog(loc_file), master_keys=set(en_entries)
                )
            )
            if loc_file.is_file()
            else {}
        )
        approval = ReviewApproval.from_messages(
            item.owner, item.key, item.english, translation_value
        )
        updated, _ = reconcile_approvals(
            item.owner,
            english_entries=en_entries,
            locale_entries=loc_entries,
            existing_records=existing,
            approvals=[approval],
        )
        save_review_metadata(meta_file, locale=locale, owner=item.owner, records=updated)
        return None

    summary = run_interactive_review(
        items,
        input_fn=inp,
        output_fn=out,
        on_edit=lambda item, val: _record_owner_approval(item, val, write_catalog=True),
        on_accept=lambda item: (
            "No existing translation to accept"
            if item.translation is None
            else _record_owner_approval(item, item.translation, write_catalog=False)
        ),
    )
    out(
        f"\nReview session finished for {locale}: "
        f"{summary.edited} edited, {summary.accepted} accepted, "
        f"{summary.skipped} skipped, {summary.remaining} remaining."
    )
    return 0
