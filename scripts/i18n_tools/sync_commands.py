"""Coordinate translation key migrations and locale synchronization."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import catalog as catalogs
from .freshness import (
    METADATA_DIR_NAME,
    ReviewApproval,
    load_review_evidence,
)
from .history import commit, verify_history
from .references import display_path
from .sync import (
    MigrationManifest,
    MoveDeclaration,
    SyncError,
    load_migrations,
    migrations_path,
    parse_qualified_key,
    save_migrations,
    synchronize_locales,
    write_bytes_atomic,
)


def cmd_rename(args: argparse.Namespace) -> int:
    """Rename or move an English key and record the migration declaration without touching locales."""
    src_dir = Path(args.path) if getattr(args, "path", None) else catalogs.SRC_DIR
    try:
        from_owner, from_key = parse_qualified_key(args.old_key)
        to_owner, to_key = parse_qualified_key(args.new_key)
        move = MoveDeclaration.create(
            from_owner,
            from_key,
            to_owner,
            to_key,
            move_id=getattr(args, "move_id", None),
        )
        catalog_paths = catalogs.read_catalog_paths(args.file, src_dir)
        owner_masters = {catalogs.catalog_owner(path): path for path in catalog_paths}
        if from_owner not in owner_masters:
            raise SyncError(f"Unknown source owner '{from_owner}'")
        if to_owner not in owner_masters:
            raise SyncError(f"Unknown destination owner '{to_owner}'")

        from_master = owner_masters[from_owner]
        to_master = owner_masters[to_owner]
        from_data = catalogs.load_catalog(from_master)
        from_flat = dict(catalogs.flatten_catalog(from_data))
        if from_key not in from_flat:
            raise SyncError(f"Source English key '{from_owner}::{from_key}' does not exist")

        to_data = from_data if from_master == to_master else catalogs.load_catalog(to_master)
        to_flat = from_flat if from_master == to_master else dict(catalogs.flatten_catalog(to_data))
        if any(
            k == to_key or k.startswith(to_key + ".") or to_key.startswith(k + ".") for k in to_flat
        ):
            raise SyncError(f"Destination English key '{to_owner}::{to_key}' already exists")

        mig_file = migrations_path(catalogs.DEFAULT_CATALOG)
        manifest = load_migrations(mig_file)
        if any(existing.move_id == move.move_id for existing in manifest.moves):
            raise SyncError(f"Move declaration '{move.move_id}' already exists")

        value = from_flat[from_key]
        catalogs.delete_nested(from_data, from_key)
        catalogs.set_nested(to_data, to_key, value)

        backups = {
            path: path.read_bytes() if path.exists() else None
            for path in (from_master, to_master, mig_file)
        }
        try:
            catalogs.save_catalog_atomic(from_master, from_data)
            if to_master != from_master:
                catalogs.save_catalog_atomic(to_master, to_data)
            save_migrations(
                mig_file,
                MigrationManifest(
                    moves=(*manifest.moves, move),
                    retired_owners=manifest.retired_owners,
                ),
            )
        except OSError, ValueError, SyncError:
            for path, payload in backups.items():
                if payload is None:
                    path.unlink(missing_ok=True)
                elif not path.exists() or path.read_bytes() != payload:
                    write_bytes_atomic(path, payload)
            raise
    except (OSError, ValueError, SyncError, json.JSONDecodeError) as exc:
        print(f"Error renaming key: {exc}", file=sys.stderr)
        return 1

    print(f"✓ Renamed {from_owner}::{from_key} -> {to_owner}::{to_key}")
    print(f"  Recorded migration '{move.move_id}' in {display_path(mig_file)}")
    return 0


def cmd_sync(args: argparse.Namespace) -> int:
    """Synchronize declared moves, deletions, and review records across all locales."""
    src_dir = Path(args.path) if getattr(args, "path", None) else catalogs.SRC_DIR
    try:
        catalog_paths = catalogs.read_catalog_paths(args.file, src_dir, include_retired=True)
        owner_masters = {catalogs.catalog_owner(path): path for path in catalog_paths}
        locales = set(catalogs.discover_locales(catalog_paths))
        for master in catalog_paths:
            meta_dir = master.parent / METADATA_DIR_NAME
            if meta_dir.is_dir():
                for meta_file in meta_dir.glob("*.json"):
                    if meta_file.is_file() and meta_file.name != catalogs.ALIASES_FILENAME:
                        locales.add(meta_file.stem)

        approvals_by_locale: dict[str, list[ReviewApproval]] = {}
        for ev_path_str in getattr(args, "evidence", None) or ():
            ev_locale, ev_approvals = load_review_evidence(Path(ev_path_str))
            approvals_by_locale.setdefault(ev_locale, []).extend(ev_approvals)
            locales.add(ev_locale)

        revision = getattr(args, "revision", None)
        repository = (
            catalogs.DEFAULT_CATALOG.is_relative_to(catalogs.ROOT)
            and (catalogs.ROOT / ".git").exists()
        )
        if repository and revision:
            revision = commit(revision)
        result = synchronize_locales(
            owner_masters=owner_masters,
            default_catalog=catalogs.DEFAULT_CATALOG,
            locales=sorted(locales),
            load_catalog_fn=catalogs.load_catalog,
            flatten_catalog_fn=catalogs.flatten_catalog,
            approvals_by_locale=approvals_by_locale or None,
            verify_revision_fn=(lambda previous: verify_history(previous, revision or "HEAD"))
            if repository
            else None,
            target_revision=revision,
            dry_run=getattr(args, "dry_run", False),
        )
    except (OSError, ValueError, SyncError, json.JSONDecodeError) as exc:
        print(f"Synchronization failed: {exc}", file=sys.stderr)
        return 1

    summary_lines = [
        "## Summary",
        "",
        "Automated translation catalog synchronization results.",
        "",
        f"- Changed: `{'yes' if result.changed else 'no'}`",
        f"- Applied moves: `{len(result.applied_moves)}`",
        f"- Pruned keys: `{sum(len(v) for v in result.pruned_keys.values())}`",
        f"- Affected locales: `{', '.join(result.affected_locales) or 'none'}`",
    ]
    if result.applied_moves:
        summary_lines.append("")
        summary_lines.append("### Applied Moves")
        for move_id in result.applied_moves:
            summary_lines.append(f"- `{move_id}`")
    if result.pruned_keys:
        summary_lines.append("")
        summary_lines.append("### Pruned Keys")
        for loc, keys in sorted(result.pruned_keys.items()):
            summary_lines.append(f"- `{loc}`: {len(keys)} key(s)")
    summary_lines.extend(
        [
            "",
            "## Validation",
            "",
            (
                "- Planned synchronization dry run completed without errors "
                f"({len(result.files_written)} file(s) to write, "
                f"{len(result.files_removed)} file(s) to remove)."
                if getattr(args, "dry_run", False)
                else (
                    "- Applied synchronization transactionally "
                    f"({len(result.files_written)} file(s) written, "
                    f"{len(result.files_removed)} file(s) removed)."
                )
            ),
            "- Run `python scripts/i18n.py audit --strict` after applying catalog updates.",
        ]
    )
    summary_text = "\n".join(summary_lines) + "\n"

    summary_file = getattr(args, "summary_file", None)
    if summary_file:
        out_path = Path(summary_file)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(summary_text, encoding="utf-8")

    if not result.changed:
        print("✓ All locale catalogs are already synchronized (no changes).")
    else:
        mode = "Dry run" if getattr(args, "dry_run", False) else "Synchronized"
        print(
            f"✓ {mode}: {len(result.applied_moves)} move(s), "
            f"{sum(len(v) for v in result.pruned_keys.values())} pruned key(s), "
            f"{len(result.files_written)} file(s) written, "
            f"{len(result.files_removed)} file(s) removed."
        )
    return 0
