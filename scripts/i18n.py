#!/usr/bin/env python3
"""
i18n.py — Token-efficient CLI and management tool for translation catalogs.

Provides sub-commands to search, inspect, update, merge, and validate
nested JSON catalogs in src/dunamodmanager/translations/. The default audit checks
application, legacy and scoped plugin catalogs. Use --file to edit a specific catalog.

Usage:
    i18n.py inventory [--owner OWNER | --plugin ID | --workflow ID] [--json]
    i18n.py get <key>
    i18n.py set <key> <value> [--json]
    i18n.py merge <namespace> '<json_string>'
    i18n.py delete <key>
    i18n.py search <query> [--scope all|keys|values] [--limit N]
    i18n.py validate [--check-code]
"""

from __future__ import annotations

import argparse
import ast
import datetime
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

if __package__:
    from . import terminology
    from .i18n_freshness import (
        METADATA_DIR_NAME,
        FreshnessState,
        LocaleFreshnessReport,
        OwnerFreshnessReport,
        ReviewApproval,
        ReviewRecord,
        evaluate_owner_freshness,
        format_percentage,
        load_review_evidence,
        load_review_metadata,
        message_fingerprint,
        metadata_path,
        reconcile_approvals,
        save_review_metadata,
        validate_locale_code,
    )
    from .i18n_report import (
        ComponentTotals,
        DashboardData,
        analyze_pr_impact,
        render_dashboard_markdown,
        render_locale_details,
        render_pr_impact_markdown,
    )
    from .i18n_review import (
        PendingItem,
        apply_review_confirmations,
        find_relevant_terms,
        load_locale_terminology,
        load_terminology_registry,
        matches_owner_scope,
        parse_review_confirmations,
        render_pending_report,
        render_review_preview,
        run_interactive_review,
    )
    from .i18n_sync import (
        MigrationManifest,
        MoveDeclaration,
        SyncError,
        checkpoint_path,
        load_checkpoint,
        load_migrations,
        migrations_path,
        parse_qualified_key,
        save_migrations,
        synchronize_locales,
        write_bytes_atomic,
    )
    from .plugin_messages import SCHEMAS, display_fields, hook_literals
else:
    import terminology
    from i18n_freshness import (
        METADATA_DIR_NAME,
        FreshnessState,
        LocaleFreshnessReport,
        OwnerFreshnessReport,
        ReviewApproval,
        ReviewRecord,
        evaluate_owner_freshness,
        format_percentage,
        load_review_evidence,
        load_review_metadata,
        message_fingerprint,
        metadata_path,
        reconcile_approvals,
        save_review_metadata,
        validate_locale_code,
    )
    from i18n_report import (
        ComponentTotals,
        DashboardData,
        analyze_pr_impact,
        render_dashboard_markdown,
        render_locale_details,
        render_pr_impact_markdown,
    )
    from i18n_review import (
        PendingItem,
        apply_review_confirmations,
        find_relevant_terms,
        load_locale_terminology,
        load_terminology_registry,
        matches_owner_scope,
        parse_review_confirmations,
        render_pending_report,
        render_review_preview,
        run_interactive_review,
    )
    from i18n_sync import (
        MigrationManifest,
        MoveDeclaration,
        SyncError,
        checkpoint_path,
        load_checkpoint,
        load_migrations,
        migrations_path,
        parse_qualified_key,
        save_migrations,
        synchronize_locales,
        write_bytes_atomic,
    )
    from plugin_messages import SCHEMAS, display_fields, hook_literals

from dunamodmanager.core.message_contracts import (
    PLURAL_CATEGORIES,
    format_fields,
    locale_entry_problem,
    markup_error,
    markup_signature,
    placeholders_match,
    translation_contract_error,
)

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CATALOG = ROOT / "src" / "dunamodmanager" / "translations" / "en-US.json"
DEFAULT_PLUGIN_CATALOG = DEFAULT_CATALOG.parent / "game_plugins" / DEFAULT_CATALOG.name
ALIASES_FILENAME = "aliases.json"
SRC_DIR = ROOT / "src" / "dunamodmanager"


def load_catalog(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f, object_pairs_hook=unique_catalog_object)
        if isinstance(data, dict):
            return data
        raise ValueError(f"Catalog root must be a JSON object: {path}")


def unique_catalog_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    data: dict[str, Any] = {}
    for key, value in pairs:
        if key in data:
            raise ValueError(f"Duplicate JSON property '{key}'")
        data[key] = value
    return data


def save_catalog_atomic(path: Path, data: dict[str, Any]) -> None:
    """Save catalog atomically with fsync and standard 2-space indentation."""
    path.parent.mkdir(parents=True, exist_ok=True)
    dir_name = path.parent
    serialized = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
    except FileNotFoundError:
        mode = 0o644

    tmp_name = None
    try:
        with tempfile.NamedTemporaryFile("w", dir=dir_name, delete=False, encoding="utf-8") as tmp:
            tmp_name = tmp.name
            tmp.write(serialized)
            tmp.flush()
            os.fsync(tmp.fileno())

        os.chmod(tmp_name, mode)
        os.replace(tmp_name, path)
        tmp_name = None
    finally:
        if tmp_name and os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def get_nested(data: dict[str, Any], key_path: str) -> Any:
    parts = key_path.strip().split(".")
    curr: Any = data
    for part in parts:
        if not isinstance(curr, dict) or part not in curr:
            return None
        curr = curr[part]
    return curr


def set_nested(data: dict[str, Any], key_path: str, value: Any) -> None:
    parts = key_path.strip().split(".")
    curr = data
    for i, part in enumerate(parts[:-1]):
        if part not in curr or not isinstance(curr[part], dict):
            curr[part] = {}
        curr = curr[part]
    curr[parts[-1]] = value


def delete_nested(data: dict[str, Any], key_path: str) -> bool:
    parts = key_path.strip().split(".")
    curr = data
    stack: list[tuple[dict[str, Any], str]] = []
    for part in parts[:-1]:
        if not isinstance(curr, dict) or part not in curr:
            return False
        stack.append((curr, part))
        curr = curr[part]

    last = parts[-1]
    if isinstance(curr, dict) and last in curr:
        del curr[last]
        # Clean up empty parent dicts
        for parent, key in reversed(stack):
            if isinstance(parent.get(key), dict) and not parent[key]:
                del parent[key]
            else:
                break
        return True
    return False


def deep_merge(target: dict[str, Any], source: dict[str, Any]) -> None:
    for k, v in source.items():
        if k in target and isinstance(target[k], dict) and isinstance(v, dict):
            deep_merge(target[k], v)
        else:
            target[k] = v


def flatten_catalog(
    data: dict[str, Any], prefix: str = "", *, master_keys: set[str] | None = None
) -> list[tuple[str, Any]]:
    items: list[tuple[str, Any]] = []
    for k, v in data.items():
        full_key = f"{prefix}.{k}" if prefix else k
        is_plural_leaf = (
            isinstance(v, dict)
            and bool(PLURAL_CATEGORIES.intersection(v))
            and not any(isinstance(child, dict) for child in v.values())
        )
        if (
            isinstance(v, dict)
            and not is_plural_leaf
            and (master_keys is None or full_key not in master_keys)
        ):
            items.extend(flatten_catalog(v, full_key, master_keys=master_keys))
        else:
            items.append((full_key, v))
    return items


def load_catalog_entries(
    paths: tuple[Path, ...], *, master_keys: set[str] | None = None
) -> dict[str, Any]:
    return catalog_entries_and_sources(paths, master_keys=master_keys)[0]


def catalog_entries_and_sources(
    paths: tuple[Path, ...], *, master_keys: set[str] | None = None
) -> tuple[dict[str, Any], dict[str, Path]]:
    """Read one locale's effective keyspace, rejecting ambiguous key ownership."""
    entries: dict[str, Any] = {}
    owners: dict[str, Path] = {}
    for path in paths:
        if not path.is_file():
            raise ValueError(f"Catalog file not found: {path}")
        try:
            prefix = catalog_prefix(path)
            local_keys = (
                {k.removeprefix(prefix) for k in master_keys if k.startswith(prefix)}
                if master_keys
                else None
            )
            flattened = flatten_catalog(load_catalog(path), master_keys=local_keys)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{path}:{exc.lineno}:{exc.colno}: error: {exc.msg}") from exc
        except (OSError, ValueError) as exc:
            raise ValueError(f"{path}: error: {exc}") from exc
        for key, value in flattened:
            if "::" in key:
                raise ValueError(f"{path}: reserved owner separator in key {key!r}")
            key = prefix + key
            if key in owners:
                raise ValueError(f"Duplicate catalog key '{key}' in {owners[key]} and {path}")
            entries[key] = value
            owners[key] = path

    for key in entries:
        prefix, _, _ = key.rpartition(".")
        while prefix:
            if prefix in entries:
                raise ValueError(
                    f"Catalog key '{prefix}' in {owners[prefix]} conflicts with "
                    f"'{key}' in {owners[key]}"
                )
            prefix, _, _ = prefix.rpartition(".")
    return entries, owners


def plugin_owner(directory: Path) -> str:
    if directory.parent.name == "_workflows":
        return f"workflow:{directory.name}"
    return "generic" if directory.name == "generic" else f"plugin:{directory.name}"


def catalog_prefix(path: Path) -> str:
    directory = path.parent.parent
    if path.parent.name == "translations" and directory.parent.name in {"plugins", "_workflows"}:
        return plugin_owner(directory) + "::"
    return ""


def catalog_owner(path: Path) -> str:
    prefix = catalog_prefix(path)
    if prefix:
        return prefix.removesuffix("::")
    return "legacy" if path == DEFAULT_PLUGIN_CATALOG else "app"


def discover_locales(catalog_paths: tuple[Path, ...]) -> list[str]:
    locales: set[str] = set()
    for master in catalog_paths:
        for path in sorted(master.parent.glob("*.json")):
            if (
                path.is_file()
                and path.resolve() != master.resolve()
                and not path.name.startswith(".")
            ):
                locales.add(path.stem)
    return sorted(locales)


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
    paths = catalog_paths if catalog_paths is not None else read_catalog_paths(None, src_dir)
    all_entries, _ = catalog_entries_and_sources(paths)
    usage: dict[str, list[CodeReference]] = {}
    if src_dir.is_dir():
        refs = extract_code_references(src_dir, set(all_entries))
        usage = usage_by_key(refs, set(all_entries))

    reports: list[OwnerFreshnessReport] = []
    for master in paths:
        owner = catalog_owner(master)
        if not matches_owner_scope(
            owner,
            component=component,
            owner_filter=owner_filter,
            plugin=plugin,
            workflow=workflow,
        ):
            continue
        prefix = catalog_prefix(master)
        english_entries = dict(flatten_catalog(load_catalog(master)))
        invariant_keys = {
            key for key in english_entries if invariant_only(usage.get(prefix + key, []))
        }
        locale_file = master.parent / f"{safe_locale}.json"
        if locale_file.is_file():
            locale_entries = dict(
                flatten_catalog(load_catalog(locale_file), master_keys=set(english_entries))
            )
        else:
            locale_entries = {}

        meta_file = metadata_path(master, safe_locale)
        meta_error: str | None = None
        try:
            records = load_review_metadata(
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


def read_catalog_paths(
    file: str | None, src: Path = SRC_DIR, *, include_retired: bool = False
) -> tuple[Path, ...]:
    if file:
        return (Path(file),)
    plugins = src / "configs" / "plugins"
    scoped = sorted(
        folder / "en-US.json"
        for pattern in ("*/translations", "_workflows/*/translations")
        for folder in plugins.glob(pattern)
        if folder.is_dir()
    )
    base: list[Path] = [DEFAULT_CATALOG]
    if DEFAULT_PLUGIN_CATALOG.is_file():
        base.append(DEFAULT_PLUGIN_CATALOG)
    if not include_retired and any(not p.exists() for p in scoped):
        retired = set(load_migrations(migrations_path(DEFAULT_CATALOG)).retired_owners)
        scoped = [p for p in scoped if p.exists() or catalog_owner(p) not in retired]
    return (*base, *scoped)


def aliases_path(default_catalog: Path = DEFAULT_CATALOG) -> Path:
    return default_catalog.parent / METADATA_DIR_NAME / ALIASES_FILENAME


def validate_aliases(path: Path, english_entries: dict[str, Any]) -> list[str]:
    """Validate legacy key aliases against the active English owner catalogs."""
    if not path.is_file():
        return []
    try:
        data = load_catalog(path)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        return [f"{path}: {exc}"]
    issues: list[str] = []
    for legacy_key, target in sorted(data.items()):
        if not isinstance(legacy_key, str) or not legacy_key.strip():
            issues.append(f"{path}: alias key must be a non-empty string")
            continue
        if legacy_key in english_entries:
            issues.append(f"{path}: alias '{legacy_key}' collides with an active catalog key")
            continue
        if not isinstance(target, dict):
            issues.append(f"{path}: alias '{legacy_key}' must map to an object")
            continue
        owner = target.get("owner")
        key = target.get("key")
        literal = target.get("literal")
        if owner is not None or key is not None:
            if (
                set(target) != {"owner", "key"}
                or not isinstance(owner, str)
                or not owner.strip()
                or not isinstance(key, str)
                or not key.strip()
            ):
                issues.append(f"{path}: alias '{legacy_key}' has invalid owner/key target")
                continue
            qualified = f"{owner}::{key}"
            if qualified not in english_entries:
                issues.append(
                    f"{path}: alias '{legacy_key}' targets missing English key '{qualified}'"
                )
        elif set(target) == {"literal"} and isinstance(literal, str) and literal.strip():
            continue
        else:
            issues.append(
                f"{path}: alias '{legacy_key}' must specify either owner/key or a non-empty literal"
            )
    return issues


def cmd_get(args: argparse.Namespace) -> int:
    catalog_path = Path(args.file) if args.file else DEFAULT_CATALOG
    data = load_catalog(catalog_path)
    val = get_nested(data, args.key)
    if val is None:
        print(f"Key not found: {args.key}", file=sys.stderr)
        return 1
    if isinstance(val, (dict, list)):
        print(json.dumps(val, indent=2, ensure_ascii=False))
    else:
        print(val)
    return 0


def cmd_set(args: argparse.Namespace) -> int:
    catalog_path = Path(args.file) if args.file else DEFAULT_CATALOG
    data = load_catalog(catalog_path)

    raw_val = args.value
    if args.json:
        try:
            val = json.loads(raw_val, object_pairs_hook=unique_catalog_object)
        except (json.JSONDecodeError, ValueError) as exc:
            print(f"Error parsing JSON value: {exc}", file=sys.stderr)
            return 1
    else:
        val = raw_val

    set_nested(data, args.key, val)
    save_catalog_atomic(catalog_path, data)
    print(f"✓ Updated '{args.key}' in {catalog_path}")
    return 0


def cmd_merge(args: argparse.Namespace) -> int:
    catalog_path = Path(args.file) if args.file else DEFAULT_CATALOG
    data = load_catalog(catalog_path)

    try:
        if args.data.startswith("@"):
            content = Path(args.data[1:]).read_text(encoding="utf-8")
        else:
            content = args.data
        incoming = json.loads(content, object_pairs_hook=unique_catalog_object)
        if not isinstance(incoming, dict):
            raise ValueError("Merged payload must be a JSON object.")
    except Exception as exc:
        print(f"Error parsing merge payload: {exc}", file=sys.stderr)
        return 1

    if args.namespace:
        curr = get_nested(data, args.namespace)
        if curr is None or not isinstance(curr, dict):
            set_nested(data, args.namespace, {})
            curr = get_nested(data, args.namespace)
        deep_merge(curr, incoming)
    else:
        deep_merge(data, incoming)

    save_catalog_atomic(catalog_path, data)
    print(f"✓ Merged namespace '{args.namespace or '<root>'} into {catalog_path}")
    return 0


def cmd_delete(args: argparse.Namespace) -> int:
    catalog_path = Path(args.file) if args.file else DEFAULT_CATALOG
    data = load_catalog(catalog_path)
    if delete_nested(data, args.key):
        save_catalog_atomic(catalog_path, data)
        print(f"✓ Deleted '{args.key}' from {catalog_path}")
        return 0
    print(f"Key not found: {args.key}", file=sys.stderr)
    return 1


def cmd_search(args: argparse.Namespace) -> int:
    catalog_path = Path(args.file) if args.file else DEFAULT_CATALOG
    data = load_catalog(catalog_path)
    query = args.query.lower()
    scope = args.scope
    limit = args.limit

    flattened = flatten_catalog(data)
    matches: list[tuple[str, Any]] = []

    for full_key, val in flattened:
        key_matches = query in full_key.lower()
        val_str = json.dumps(val, ensure_ascii=False) if isinstance(val, dict) else str(val)
        val_matches = query in val_str.lower()

        if scope == "keys" and key_matches:
            matches.append((full_key, val))
        elif scope == "values" and val_matches:
            matches.append((full_key, val))
        elif scope == "all" and (key_matches or val_matches):
            matches.append((full_key, val))

    if not matches:
        print(f"No translation entries found matching: '{args.query}'")
        return 0

    print(f"Found {len(matches)} matching translation(s):")
    for k, v in matches[:limit]:
        if isinstance(v, dict):
            val_repr = json.dumps(v, ensure_ascii=False)
        else:
            val_repr = f'"{v}"'
        print(f"  {k}: {val_repr}")

    if len(matches) > limit:
        print(f"  ... and {len(matches) - limit} more (increase --limit to view all)")
    return 0


@dataclass
class CodeReference:
    key: str
    file_rel: str
    line: int
    func_name: str
    # Types: "static", "dynamic_exact", "dynamic_pattern",
    #        "dynamic_prefix", "annotated", "warn_dynamic"
    ref_type: str
    error: str | None = None
    call_node: ast.Call | None = None
    kwargs: set[str] | None = None
    owner: str = "app"
    context: str = ""
    invariant: bool = False


def extract_file_translation_references(
    py_file: Path,
    catalog_keys: set[str],
) -> list[CodeReference]:
    """Extract all translation call references from a single Python file using AST analysis."""
    try:
        source_text = py_file.read_text(encoding="utf-8")
        tree = ast.parse(source_text, filename=str(py_file))
    except (OSError, UnicodeError, SyntaxError) as exc:
        return [
            CodeReference(
                key="",
                file_rel=str(py_file),
                line=0,
                func_name="",
                ref_type="scan_error",
                error=str(exc),
            )
        ]

    try:
        rel = str(py_file.relative_to(ROOT))
    except ValueError:
        rel = str(py_file)
    lines = source_text.splitlines()

    # 1. Index dictionary mappings, lists, and collections
    dict_constants: dict[str, list[str]] = {}
    tuple_items: dict[tuple[str, int], list[str]] = {}
    list_constants: dict[str, list[str]] = {}
    unpacked_vars: dict[str, tuple[str, int]] = {}
    var_assignments: dict[str, list[tuple[int, ast.AST]]] = {}

    for node in ast.walk(tree):
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            target = node.targets[0] if isinstance(node, ast.Assign) else node.target
            target_name = None
            if isinstance(target, ast.Name):
                target_name = target.id
                if node.value is not None:
                    var_assignments.setdefault(target.id, []).append((node.lineno, node.value))
            elif isinstance(target, ast.Attribute):
                target_name = target.attr
                if node.value is not None:
                    var_assignments.setdefault(target.attr, []).append((node.lineno, node.value))
            elif isinstance(target, (ast.Tuple, ast.List)):
                # Record unpacked variables (e.g. prop, desc, can_hide = win._column_meta[...])
                val = node.value
                coll_name = None
                if isinstance(val, ast.Subscript):
                    if isinstance(val.value, ast.Name):
                        coll_name = val.value.id
                    elif isinstance(val.value, ast.Attribute):
                        coll_name = val.value.attr
                if coll_name:
                    for idx, elt in enumerate(target.elts):
                        if isinstance(elt, ast.Name):
                            unpacked_vars[elt.id] = (coll_name, idx)

            if target_name and isinstance(node.value, ast.Dict):
                str_vals = [
                    v.value
                    for v in node.value.values
                    if isinstance(v, ast.Constant) and isinstance(v.value, str)
                ]
                if str_vals:
                    dict_constants[target_name] = str_vals
                for value in node.value.values:
                    if isinstance(value, ast.Tuple):
                        for index, item in enumerate(value.elts):
                            if isinstance(item, ast.Constant) and isinstance(item.value, str):
                                tuple_items.setdefault((target_name, index), []).append(item.value)
            elif target_name and isinstance(node.value, (ast.List, ast.Tuple, ast.Set)):
                str_vals = []
                for el in node.value.elts:
                    if isinstance(el, ast.Constant) and isinstance(el.value, str):
                        str_vals.append(el.value)
                    elif (
                        isinstance(el, ast.Tuple)
                        and el.elts
                        and isinstance(el.elts[0], ast.Constant)
                        and isinstance(el.elts[0].value, str)
                    ):
                        str_vals.append(el.elts[0].value)
                if str_vals:
                    list_constants[target_name] = str_vals

    def _get_latest_assignment(var_name: str, lineno: int) -> ast.AST | None:
        assigns = var_assignments.get(var_name, [])
        prior = sorted([(line, val) for line, val in assigns if line < lineno], key=lambda x: x[0])
        if prior:
            return prior[-1][1]
        return None

    references: list[CodeReference] = []
    trans_funcs = {"translate", "translate_plural", "translate_markup", "t"}
    translation_aliases = {name: name for name in trans_funcs}
    translation_modules: set[str] = set()
    for imported in ast.walk(tree):
        if isinstance(imported, ast.ImportFrom):
            module = imported.module or ""
            if module == "dunamodmanager.core.i18n" or module.startswith(
                "dunamodmanager.core.i18n."
            ):
                translation_aliases.update(
                    (alias.asname or alias.name, alias.name)
                    for alias in imported.names
                    if alias.name in trans_funcs
                )
            if module == "dunamodmanager.core":
                translation_modules.update(
                    alias.asname or alias.name for alias in imported.names if alias.name == "i18n"
                )
        elif isinstance(imported, ast.Import):
            for alias in imported.names:
                if alias.name == "dunamodmanager.core.i18n":
                    translation_modules.add(alias.asname or alias.name)

    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and node.args):
            continue

        call_node: ast.Call = node
        call_lineno: int = getattr(node, "lineno", 0)

        func_name: str | None = None
        if isinstance(node.func, ast.Name):
            func_name = translation_aliases.get(node.func.id)
        elif isinstance(node.func, ast.Attribute) and node.func.attr in trans_funcs:
            receiver = ast.unparse(node.func.value)
            first_arg_is_key = isinstance(node.args[0], ast.Constant) and isinstance(
                node.args[0].value, str
            )
            # Coordinate transforms such as ctx.translate(x, y) are not i18n.
            # Retain keyed translator calls, known imported modules, and self
            # methods without treating every same-named method as translation.
            if first_arg_is_key or receiver in translation_modules or receiver == "self":
                func_name = node.func.attr

        if not func_name or func_name not in trans_funcs:
            continue

        resolved_func_name: str = func_name
        first_arg = node.args[0]
        call_kwargs = {kw.arg for kw in node.keywords if kw.arg}

        # Check comment annotation first (# i18n-keys: key1, key2)
        comment_keys = []
        for lnum in (call_lineno - 1, call_lineno):
            if 1 <= lnum <= len(lines):
                line_text = lines[lnum - 1]
                if "# i18n-keys:" in line_text:
                    raw = line_text.split("# i18n-keys:", 1)[1]
                    comment_keys = [k.strip() for k in raw.split(",") if k.strip()]

        def resolve_expr(arg_node: ast.AST) -> None:
            # 1. Constant static string
            if isinstance(arg_node, ast.Constant) and isinstance(arg_node.value, str):
                references.append(
                    CodeReference(
                        key=arg_node.value,
                        file_rel=rel,
                        line=call_lineno,
                        func_name=resolved_func_name,
                        ref_type="static",
                        call_node=call_node,
                        kwargs=call_kwargs,
                    )
                )
                return

            # 2. IfExp (ternary)
            if isinstance(arg_node, ast.IfExp):
                resolve_expr(arg_node.body)
                resolve_expr(arg_node.orelse)
                return

            # 3. JoinedStr (f-string)
            if isinstance(arg_node, ast.JoinedStr):
                fmt_names = [
                    v.value.id
                    for v in arg_node.values
                    if isinstance(v, ast.FormattedValue) and isinstance(v.value, ast.Name)
                ]
                resolved_any = False
                for fn in fmt_names:
                    source = unpacked_vars.get(fn, (fn, 0))
                    candidates = tuple_items.get(source) or list_constants.get(fn, [])

                    for cand in candidates:
                        expanded = ""
                        for v in arg_node.values:
                            if isinstance(v, ast.Constant):
                                expanded += str(v.value)
                            elif isinstance(v, ast.FormattedValue):
                                expanded += cand
                        resolved_any = True
                        references.append(
                            CodeReference(
                                key=expanded,
                                file_rel=rel,
                                line=call_lineno,
                                func_name=resolved_func_name,
                                ref_type="dynamic_exact",
                                call_node=call_node,
                                kwargs=call_kwargs,
                            )
                        )
                if not resolved_any:
                    pattern = "^"
                    for v in arg_node.values:
                        if isinstance(v, ast.Constant):
                            pattern += re.escape(str(v.value))
                        else:
                            pattern += r"[a-zA-Z0-9_-]+"
                    pattern += "$"
                    rx = re.compile(pattern)
                    matches = [k for k in catalog_keys if rx.match(k)]
                    if matches:
                        for m in matches:
                            references.append(
                                CodeReference(
                                    key=m,
                                    file_rel=rel,
                                    line=call_lineno,
                                    func_name=resolved_func_name,
                                    ref_type="dynamic_pattern",
                                    call_node=call_node,
                                    kwargs=call_kwargs,
                                )
                            )
                    else:
                        references.append(
                            CodeReference(
                                key=pattern,
                                file_rel=rel,
                                line=call_lineno,
                                func_name=resolved_func_name,
                                ref_type="dynamic_pattern",
                                error=f"Dynamic pattern /{pattern}/ matched 0 keys in catalog",
                                call_node=call_node,
                                kwargs=call_kwargs,
                            )
                        )
                return

            # 4. BinOp (+) string concatenation
            if isinstance(arg_node, ast.BinOp) and isinstance(arg_node.op, ast.Add):
                if isinstance(arg_node.left, ast.Constant) and isinstance(arg_node.left.value, str):
                    prefix = arg_node.left.value
                    resolved_any = False
                    if isinstance(arg_node.right, ast.Name):
                        right_name = arg_node.right.id
                        for pool in (list_constants, dict_constants):
                            for pool_key, candidates in pool.items():
                                if (
                                    pool_key == right_name
                                    or right_name in pool_key
                                    or "unit" in right_name
                                ):
                                    for cand in candidates:
                                        resolved_any = True
                                        references.append(
                                            CodeReference(
                                                key=prefix + cand,
                                                file_rel=rel,
                                                line=call_lineno,
                                                func_name=resolved_func_name,
                                                ref_type="dynamic_exact",
                                                call_node=call_node,
                                                kwargs=call_kwargs,
                                            )
                                        )
                    if not resolved_any:
                        matches = [k for k in catalog_keys if k.startswith(prefix)]
                        if matches:
                            for m in matches:
                                references.append(
                                    CodeReference(
                                        key=m,
                                        file_rel=rel,
                                        line=call_lineno,
                                        func_name=resolved_func_name,
                                        ref_type="dynamic_prefix",
                                        call_node=call_node,
                                        kwargs=call_kwargs,
                                    )
                                )
                        else:
                            references.append(
                                CodeReference(
                                    key=prefix + "*",
                                    file_rel=rel,
                                    line=call_lineno,
                                    func_name=resolved_func_name,
                                    ref_type="dynamic_prefix",
                                    error=f"Prefix '{prefix}' matched 0 keys in catalog",
                                    call_node=call_node,
                                    kwargs=call_kwargs,
                                )
                            )
                elif isinstance(arg_node.right, ast.Constant) and isinstance(
                    arg_node.right.value, str
                ):
                    suffix = arg_node.right.value
                    matches = [k for k in catalog_keys if k.endswith(suffix)]
                    if matches:
                        for m in matches:
                            references.append(
                                CodeReference(
                                    key=m,
                                    file_rel=rel,
                                    line=call_lineno,
                                    func_name=resolved_func_name,
                                    ref_type="dynamic_prefix",
                                    call_node=call_node,
                                    kwargs=call_kwargs,
                                )
                            )
                    else:
                        references.append(
                            CodeReference(
                                key="*" + suffix,
                                file_rel=rel,
                                line=call_lineno,
                                func_name=resolved_func_name,
                                ref_type="dynamic_prefix",
                                error=f"Suffix '{suffix}' matched 0 keys in catalog",
                                call_node=call_node,
                                kwargs=call_kwargs,
                            )
                        )
                return

            # 5. Subscript map
            if isinstance(arg_node, ast.Subscript) and isinstance(arg_node.value, ast.Name):
                var_name = arg_node.value.id
                if var_name in dict_constants:
                    for k in dict_constants[var_name]:
                        references.append(
                            CodeReference(
                                key=k,
                                file_rel=rel,
                                line=call_lineno,
                                func_name=resolved_func_name,
                                ref_type="dynamic_exact",
                                call_node=call_node,
                                kwargs=call_kwargs,
                            )
                        )
                    return
                elif var_name in list_constants:
                    for k in list_constants[var_name]:
                        references.append(
                            CodeReference(
                                key=k,
                                file_rel=rel,
                                line=call_lineno,
                                func_name=resolved_func_name,
                                ref_type="dynamic_exact",
                                call_node=call_node,
                                kwargs=call_kwargs,
                            )
                        )
                    return

            # 6. Local Name lookup
            if isinstance(arg_node, ast.Name):
                var_name = arg_node.id
                latest_assign = _get_latest_assignment(var_name, call_lineno)
                if latest_assign is not None:
                    resolve_expr(latest_assign)
                    return

                matched_pool = None
                for _, pool_vals in list_constants.items():
                    if any(k in catalog_keys for k in pool_vals):
                        matched_pool = pool_vals
                        break
                if matched_pool:
                    for v in matched_pool:
                        if v in catalog_keys:
                            references.append(
                                CodeReference(
                                    key=v,
                                    file_rel=rel,
                                    line=call_lineno,
                                    func_name=resolved_func_name,
                                    ref_type="dynamic_exact",
                                    call_node=call_node,
                                    kwargs=call_kwargs,
                                )
                            )
                    return

            # 7. Unresolvable dynamic expression
            expr_str = ast.unparse(arg_node) if hasattr(ast, "unparse") else "expr"
            references.append(
                CodeReference(
                    key=expr_str,
                    file_rel=rel,
                    line=call_lineno,
                    func_name=resolved_func_name,
                    ref_type="warn_dynamic",
                    error=f"Unresolvable dynamic translation expression: {expr_str}",
                    call_node=call_node,
                    kwargs=call_kwargs,
                )
            )

        reference_start = len(references)
        resolve_expr(first_arg)
        if len(references) == reference_start:
            references.append(
                CodeReference(
                    key=ast.unparse(first_arg),
                    file_rel=rel,
                    line=call_lineno,
                    func_name=resolved_func_name,
                    ref_type="warn_dynamic",
                    error="Unresolvable dynamic translation expression",
                    call_node=call_node,
                    kwargs=call_kwargs,
                )
            )
        # An annotation can document unresolved dynamic input, never replace a
        # statically derived key (including missing keys).
        if comment_keys and any(
            ref.ref_type == "warn_dynamic" for ref in references[reference_start:]
        ):
            references[reference_start:] = [
                ref for ref in references[reference_start:] if ref.ref_type != "warn_dynamic"
            ]
            references.extend(
                CodeReference(
                    key=key,
                    file_rel=rel,
                    line=call_lineno,
                    func_name=resolved_func_name,
                    ref_type="annotated",
                    call_node=call_node,
                    kwargs=call_kwargs,
                )
                for key in comment_keys
            )

    return references


_CODE_REFS_CACHE: dict[tuple[str, frozenset[str]], list[CodeReference]] = {}


def clear_code_refs_cache() -> None:
    _CODE_REFS_CACHE.clear()


def _plugin_translation_references(path: Path) -> list[CodeReference]:
    try:
        fields = display_fields(path)
    except (OSError, ValueError, yaml.YAMLError) as exc:
        return [CodeReference("", str(path), 0, "", "scan_error", error=str(exc))]
    return [
        CodeReference(
            field.key,
            str(path),
            field.line,
            "translate_config_text",
            "static" if field.key else "scan_error",
            error=field.error,
            context=field.context,
            invariant=field.invariant,
        )
        for field in fields
    ]


def bind_plugin_refs(refs: list[CodeReference], path: Path) -> None:
    for ref in refs:
        ref.owner = plugin_owner(path.parent)
        if ref.key.startswith("local."):
            ref.key = ref.owner + "::" + ref.key[6:]
        elif ref.key.startswith("shared."):
            ref.key = "generic::" + ref.key[7:]


def extract_code_references(
    src_dir: Path,
    catalog_keys: set[str] | None = None,
) -> list[CodeReference]:
    """Scan Python translation calls and bundled troubleshooting catalog references."""
    if not src_dir.is_dir():
        return [
            CodeReference(
                key="",
                file_rel=str(src_dir),
                line=0,
                func_name="",
                ref_type="scan_error",
                error="Source directory does not exist",
            )
        ]
    if catalog_keys is None:
        catalog_keys = set(load_catalog_entries(read_catalog_paths(None)))

    cache_key = (str(src_dir.resolve()), frozenset(catalog_keys))
    if cache_key in _CODE_REFS_CACHE:
        return _CODE_REFS_CACHE[cache_key]

    i18n_framework_dir = src_dir / "core" / "i18n"
    all_refs: list[CodeReference] = []

    def walk_error(exc: OSError) -> None:
        raise exc

    try:
        source_files = sorted(
            Path(directory) / name
            for directory, _, names in os.walk(src_dir, onerror=walk_error)
            for name in names
            if name.endswith(".py")
        )
    except OSError as exc:
        return [
            CodeReference(
                key="",
                file_rel=str(src_dir),
                line=0,
                func_name="",
                ref_type="scan_error",
                error=str(exc),
            )
        ]
    if not source_files:
        return [
            CodeReference(
                key="",
                file_rel=str(src_dir),
                line=0,
                func_name="",
                ref_type="scan_error",
                error="No Python source files found",
            )
        ]
    for py_file in source_files:
        refs = extract_file_translation_references(py_file, catalog_keys)
        if py_file.is_relative_to(i18n_framework_dir):
            # Ignore framework forwarding methods, retain literal fallback messages.
            refs = [ref for ref in refs if ref.ref_type in ("static", "scan_error")]
        if py_file.is_relative_to(src_dir / "configs" / "plugins"):
            bind_plugin_refs(refs, py_file)
        elif py_file.is_relative_to(src_dir / "cli"):
            for ref in refs:
                ref.context = "cli"
        all_refs.extend(refs)

    plugins_dir = src_dir / "configs" / "plugins"
    for filename in SCHEMAS:
        for path in sorted(plugins_dir.rglob(filename)):
            refs = _plugin_translation_references(path)
            bind_plugin_refs(refs, path)
            all_refs.extend(refs)

    _CODE_REFS_CACHE[cache_key] = all_refs
    return all_refs


def extract_code_translation_keys(src_dir: Path) -> dict[str, list[str]]:
    """Scan Python ASTs for translation keys (backwards-compatible dictionary)."""
    results: dict[str, list[str]] = {}
    refs = extract_code_references(src_dir)
    for ref in refs:
        if ref.ref_type in ("static", "dynamic_exact", "annotated") and not ref.error:
            results.setdefault(ref.key, []).append(f"{ref.file_rel}:{ref.line}")
    return results


def _help_queue(wiki: Path, locale: str) -> list[PendingItem]:
    from dunamodmanager.core.services.wiki_docs_service import GENERATED_PAGE_IDS, WikiDocsService

    validate_locale_code(locale)
    folder = wiki / "locales" / locale
    if folder.resolve() != wiki.resolve() / "locales" / locale:
        raise ValueError("Unsafe Help locale path")
    if folder.exists():
        for report in WikiDocsService.validate_localized_wiki(wiki, locale=locale):
            if report.errors:
                raise ValueError("\n".join(report.errors))
    manifest = load_catalog(folder / "manifest.json")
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
    manifest = load_catalog(manifest_path) or {"version": 1, "locale": locale, "pages": {}}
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
        save_catalog_atomic(manifest_path, manifest)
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
            for item in _help_queue((docs_dir or ROOT / "docs") / "wiki", locale)
            if missing_only == outdated_only
            or (item.state == FreshnessState.MISSING) == missing_only
        ]
    paths = catalog_paths if catalog_paths is not None else read_catalog_paths(None, src_dir)
    report = evaluate_locale_freshness(
        src_dir,
        locale,
        catalog_paths=paths,
        component=component,
        owner_filter=owner_filter,
        plugin=plugin,
        workflow=workflow,
    )
    all_entries, _ = catalog_entries_and_sources(paths)
    usage_map: dict[str, list[CodeReference]] = {}
    if src_dir.is_dir():
        refs = extract_code_references(src_dir, set(all_entries))
        usage_map = usage_by_key(refs, set(all_entries))
    resolved_docs = docs_dir if docs_dir is not None else ROOT / "docs"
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
        prefix = catalog_prefix(owner_report.english_file)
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


def _validate_community_locale(locale: str) -> str:
    safe_locale = validate_locale_code(locale)
    if safe_locale.casefold() == terminology.DEFAULT_LOCALE.casefold():
        raise ValueError(
            f"'{safe_locale}' is the source locale and cannot be targeted as a community locale."
        )
    return safe_locale


def cmd_pending(args: argparse.Namespace) -> int:
    """List missing and outdated translations grouped by owner with usage and terminology."""
    src_dir = Path(args.path) if getattr(args, "path", None) else SRC_DIR
    docs_dir = (
        Path(args.docs)
        if getattr(args, "docs", None)
        else (ROOT if src_dir == SRC_DIR else src_dir.parent) / "docs"
    )
    try:
        locale = _validate_community_locale(args.locale)
        catalog_paths = read_catalog_paths(args.file, src_dir)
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
    src_dir = Path(args.path) if getattr(args, "path", None) else SRC_DIR
    docs_dir = (
        Path(args.docs)
        if getattr(args, "docs", None)
        else (ROOT if src_dir == SRC_DIR else src_dir.parent) / "docs"
    )
    try:
        locale = _validate_community_locale(args.locale)
        catalog_paths = read_catalog_paths(args.file, src_dir)
    except (OSError, ValueError) as exc:
        print(exc, file=sys.stderr)
        return 1

    owner_masters = {catalog_owner(path): path for path in catalog_paths}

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
                en_entries = dict(flatten_catalog(load_catalog(master)))
                owner_english[owner] = en_entries
                loc_file = master.parent / f"{locale}.json"
                owner_locale[owner] = (
                    dict(flatten_catalog(load_catalog(loc_file), master_keys=set(en_entries)))
                    if loc_file.is_file()
                    else {}
                )
                owner_records[owner] = load_review_metadata(
                    metadata_path(master, locale), expected_locale=locale, expected_owner=owner
                )

            help_items = {}
            if any(c.owner == "help" for c in confirmations):
                help_items = {i.key: i for i in _help_queue(docs_dir / "wiki", locale)}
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
                en_entries = dict(flatten_catalog(load_catalog(master)))
                loc_file = master.parent / f"{locale}.json"
                loc_entries = (
                    dict(flatten_catalog(load_catalog(loc_file), master_keys=set(en_entries)))
                    if loc_file.is_file()
                    else {}
                )
                meta_file = metadata_path(master, locale)
                existing = load_review_metadata(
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
        en_entries = dict(flatten_catalog(load_catalog(master)))
        loc_file = master.parent / f"{locale}.json"
        meta_file = metadata_path(master, locale)
        try:
            existing = load_review_metadata(
                meta_file, expected_locale=locale, expected_owner=item.owner
            )
        except ValueError as exc:
            return f"Failed to load review metadata ({meta_file}): {exc}"
        if write_catalog:
            loc_data = load_catalog(loc_file) if loc_file.is_file() else {}
            set_nested(loc_data, item.key, translation_value)
            save_catalog_atomic(loc_file, loc_data)
        loc_entries = (
            dict(flatten_catalog(load_catalog(loc_file), master_keys=set(en_entries)))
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


def _cmd_validate_locale(args: argparse.Namespace) -> int:
    """Validate a single locale using the same contract and metadata checks as CI."""
    src_dir = Path(args.path) if getattr(args, "path", None) else SRC_DIR
    docs_dir = (
        Path(args.docs)
        if getattr(args, "docs", None)
        else (ROOT / "docs" if src_dir.resolve() == SRC_DIR.resolve() else src_dir.parent / "docs")
    )
    try:
        locale = _validate_community_locale(args.locale)
        catalog_paths = read_catalog_paths(args.file, src_dir)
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
            catalog_owner(master),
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
                load_review_metadata(
                    meta_file, expected_locale=locale, expected_owner=catalog_owner(master)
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


def cmd_rename(args: argparse.Namespace) -> int:
    """Rename or move an English key and record the migration declaration without touching locales."""
    src_dir = Path(args.path) if getattr(args, "path", None) else SRC_DIR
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
        catalog_paths = read_catalog_paths(args.file, src_dir)
        owner_masters = {catalog_owner(path): path for path in catalog_paths}
        if from_owner not in owner_masters:
            raise SyncError(f"Unknown source owner '{from_owner}'")
        if to_owner not in owner_masters:
            raise SyncError(f"Unknown destination owner '{to_owner}'")

        from_master = owner_masters[from_owner]
        to_master = owner_masters[to_owner]
        from_data = load_catalog(from_master)
        from_flat = dict(flatten_catalog(from_data))
        if from_key not in from_flat:
            raise SyncError(f"Source English key '{from_owner}::{from_key}' does not exist")

        to_data = from_data if from_master == to_master else load_catalog(to_master)
        to_flat = from_flat if from_master == to_master else dict(flatten_catalog(to_data))
        if any(
            k == to_key or k.startswith(to_key + ".") or to_key.startswith(k + ".") for k in to_flat
        ):
            raise SyncError(f"Destination English key '{to_owner}::{to_key}' already exists")

        mig_file = migrations_path(DEFAULT_CATALOG)
        manifest = load_migrations(mig_file)
        if any(existing.move_id == move.move_id for existing in manifest.moves):
            raise SyncError(f"Move declaration '{move.move_id}' already exists")

        value = from_flat[from_key]
        delete_nested(from_data, from_key)
        set_nested(to_data, to_key, value)

        backups = {
            path: path.read_bytes() if path.exists() else None
            for path in (from_master, to_master, mig_file)
        }
        try:
            save_catalog_atomic(from_master, from_data)
            if to_master != from_master:
                save_catalog_atomic(to_master, to_data)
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
    src_dir = Path(args.path) if getattr(args, "path", None) else SRC_DIR
    try:
        catalog_paths = read_catalog_paths(args.file, src_dir, include_retired=True)
        owner_masters = {catalog_owner(path): path for path in catalog_paths}
        locales = set(discover_locales(catalog_paths))
        for master in catalog_paths:
            meta_dir = master.parent / METADATA_DIR_NAME
            if meta_dir.is_dir():
                for meta_file in meta_dir.glob("*.json"):
                    if meta_file.is_file() and meta_file.name != ALIASES_FILENAME:
                        locales.add(meta_file.stem)

        approvals_by_locale: dict[str, list[ReviewApproval]] = {}
        for ev_path_str in getattr(args, "evidence", None) or ():
            ev_locale, ev_approvals = load_review_evidence(Path(ev_path_str))
            approvals_by_locale.setdefault(ev_locale, []).extend(ev_approvals)
            locales.add(ev_locale)

        revision = getattr(args, "revision", None)
        repository = DEFAULT_CATALOG.is_relative_to(ROOT) and (ROOT / ".git").exists()
        if repository and revision:
            revision = _commit(revision)
        result = synchronize_locales(
            owner_masters=owner_masters,
            default_catalog=DEFAULT_CATALOG,
            locales=sorted(locales),
            load_catalog_fn=load_catalog,
            flatten_catalog_fn=flatten_catalog,
            approvals_by_locale=approvals_by_locale or None,
            verify_revision_fn=(lambda previous: _verify_history(previous, revision or "HEAD"))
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


def _git(*args: str) -> str:
    result = subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, check=False)
    if result.returncode:
        raise SyncError(result.stderr.strip() or "Git inventory read failed")
    return result.stdout


def _commit(ref: str) -> str:
    return _git("rev-parse", "--verify", "--end-of-options", ref + "^{commit}").strip()


def _git_masters(revision: str) -> dict[str, Path]:
    names = _git(
        "ls-tree",
        "-r",
        "--name-only",
        "-z",
        revision,
        "--",
        "src/dunamodmanager/translations",
        "src/dunamodmanager/configs/plugins",
    )
    paths = [
        ROOT / name
        for name in names.split("\0")
        if name.endswith("/translations/en-US.json")
        or name.endswith("/translations/game_plugins/en-US.json")
    ]
    return {catalog_owner(path): path for path in paths}


def _load_git_catalog(base_ref: str, path: Path) -> dict[str, Any] | None:
    rel = path.relative_to(ROOT).as_posix()
    if not _git("ls-tree", base_ref, "--", rel):
        return None
    data = json.loads(_git("show", f"{base_ref}:{rel}"), object_pairs_hook=unique_catalog_object)
    if not isinstance(data, dict):
        raise ValueError(f"{base_ref}:{rel}: catalog root must be a JSON object")
    return data


def _verify_history(previous: str, target: str) -> bool:
    start, end = _commit(previous), _commit(target)
    if _git("merge-base", start, end).strip() != start:
        return False
    revisions = _git(
        "rev-list",
        "--reverse",
        "--first-parent",
        f"{start}..{end}",
        "--",
        "src/dunamodmanager/translations/en-US.json",
        ":(glob)src/dunamodmanager/configs/plugins/**/translations/en-US.json",
    ).splitlines()
    inventory: dict[str, dict[str, Any]] = {}
    removed: set[tuple[str, str]] = set()
    retired = set(load_migrations(migrations_path(DEFAULT_CATALOG)).retired_owners)
    for revision in (start, *revisions):
        current = {}
        for owner, path in _git_masters(revision).items():
            catalog = _load_git_catalog(revision, path)
            if catalog is None:
                raise SyncError(f"Missing {owner} at {revision}")
            current[owner] = dict(flatten_catalog(catalog))
            for key, value in current[owner].items():
                if not isinstance(value, (str, dict)) or locale_entry_problem(value, value):
                    raise SyncError(f"Invalid English {owner}::{key} at {revision}")
        lost = set(inventory) - set(current) - retired
        if "app" not in current or lost:
            raise SyncError(f"Incomplete inventory at {revision}: {sorted(lost)}")
        for owner, old in inventory.items():
            removed.update((owner, key) for key in old.keys() - current.get(owner, {}).keys())
        # Reintroducing a deleted key before the bot lands a cleanup would
        # silently attach old translations to a potentially unrelated message.
        reused = {(o, k) for o, k in removed if k in current.get(o, {})}
        if reused:
            print(
                f"Review deleted and reintroduced keys at {revision}: {sorted(reused)}",
                file=sys.stderr,
            )
            removed.difference_update(reused)
        inventory = current
    return True


def cmd_pr_impact(args: argparse.Namespace) -> int:
    """Run read-only PR validation on the projected synchronized tree and emit an impact report."""
    src_dir = Path(args.path) if getattr(args, "path", None) else SRC_DIR
    try:
        catalog_paths = read_catalog_paths(args.file, src_dir, include_retired=True)
        owner_masters = {catalog_owner(path): path for path in catalog_paths}
        locales = discover_locales(catalog_paths)
        all_entries, _ = catalog_entries_and_sources(tuple(p for p in catalog_paths if p.is_file()))
        usage: dict[str, list[CodeReference]] = {}
        if src_dir.is_dir():
            refs = extract_code_references(src_dir, set(all_entries))
            usage = usage_by_key(refs, set(all_entries))
        invariant_by_owner: dict[str, frozenset[str]] = {}
        for owner, master in owner_masters.items():
            prefix = catalog_prefix(master)
            en_flat = dict(flatten_catalog(load_catalog(master)))
            invariant_by_owner[owner] = frozenset(
                k for k in en_flat if invariant_only(usage.get(prefix + k, []))
            )

        base_ref = getattr(args, "base_ref", None)
        base_english: dict[str, dict[str, Any]] = {}
        base_locales: dict[str, dict[str, dict[str, Any]]] | None = None
        if base_ref:
            base_ref = _commit(base_ref)
            base_locales = {}
            for owner, master in (_git_masters(base_ref) | owner_masters).items():
                raw_en = _load_git_catalog(base_ref, master)
                base_english[owner] = dict(flatten_catalog(raw_en)) if raw_en is not None else {}
                for locale in locales:
                    raw_loc = _load_git_catalog(base_ref, master.parent / f"{locale}.json")
                    if raw_loc is not None:
                        base_locales.setdefault(locale, {})[owner] = dict(
                            flatten_catalog(raw_loc, master_keys=set(base_english[owner]))
                        )
        else:
            for owner, master in owner_masters.items():
                base_english[owner] = dict(flatten_catalog(load_catalog(master)))

        report = analyze_pr_impact(
            owner_masters=owner_masters,
            default_catalog=DEFAULT_CATALOG,
            locales=locales,
            base_english=base_english,
            base_locales=base_locales,
            load_catalog_fn=load_catalog,
            flatten_catalog_fn=flatten_catalog,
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
    src_dir = Path(args.path) if getattr(args, "path", None) else SRC_DIR
    try:
        catalog_paths = read_catalog_paths(args.file, src_dir)
        locales = discover_locales(catalog_paths)
        reports = tuple(
            evaluate_locale_freshness(src_dir, locale, catalog_paths=catalog_paths)
            for locale in locales
        )
        checkpoint = load_checkpoint(checkpoint_path(DEFAULT_CATALOG))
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
        ROOT / "docs" / "wiki"
        if src_dir.resolve() == SRC_DIR.resolve()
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
            items.extend(_help_queue(wiki_dir, report.locale))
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


def cmd_validate(args: argparse.Namespace) -> int:
    if getattr(args, "locale", None):
        return _cmd_validate_locale(args)
    try:
        src_dir = Path(args.path) if getattr(args, "path", None) else SRC_DIR
        entries, sources = catalog_entries_and_sources(read_catalog_paths(args.file, src_dir))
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
        for issue in validate_aliases(aliases_path(DEFAULT_CATALOG), entries):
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
    catalog_path: Path | tuple[Path, ...] = DEFAULT_CATALOG,
    *,
    master_path: Path | tuple[Path, ...] | None = None,
) -> tuple[int, list[str]]:
    """Check translation parameter parity, plural contracts, and Pango markup sanitation."""
    paths = (catalog_path,) if isinstance(catalog_path, Path) else catalog_path
    masters = (master_path,) if isinstance(master_path, Path) else master_path
    try:
        master_entries = load_catalog_entries(masters) if masters is not None else {}
        cat_entries, sources = catalog_entries_and_sources(paths, master_keys=set(master_entries))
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


def cmd_check_params(args: argparse.Namespace) -> int:
    src_path = Path(args.path) if hasattr(args, "path") and args.path else SRC_DIR

    count, issues = check_translation_contracts(src_path, read_catalog_paths(args.file, src_path))
    if count == 0:
        print("✓ All translation contracts and parameters are valid.")
        return 0

    print(f"\nFound {count} translation contract issue(s):\n", file=sys.stderr)
    for issue in issues:
        print(f"  ✗ {issue}", file=sys.stderr)

    return 1 if any(i.startswith("Error") for i in issues) or getattr(args, "strict", False) else 0


@dataclass
class HardcodedFinding:
    file_rel: str
    line: int
    context: str
    raw_string: str


TARGET_UI_METHODS: set[str] = {
    "set_text",
    "set_label",
    "set_markup",
    "set_title",
    "set_subtitle",
    "set_description",
    "set_placeholder_text",
    "set_tooltip_text",
    "show_toast",
    "set_heading",
    "set_body",
}

TARGET_UI_PROPS: set[str] = {
    "label",
    "title",
    "subtitle",
    "description",
    "placeholder_text",
    "tooltip_text",
    "heading",
    "body",
    "text",
}

TARGET_UI_CLASSES: set[str] = {
    "Label",
    "Button",
    "CheckButton",
    "ToggleButton",
    "SearchEntry",
    "Entry",
    "ActionRow",
    "ExpanderRow",
    "PreferencesGroup",
    "ComboRow",
    "SwitchRow",
    "EntryRow",
    "MessageDialog",
    "AlertDialog",
    "StatusPage",
    "Expander",
    "Toast",
}

ICON_PREFIXES: tuple[str, ...] = (
    "dialog-",
    "edit-",
    "media-",
    "document-",
    "window-",
    "view-",
    "go-",
    "list-",
    "object-",
    "emblem-",
    "software-",
    "preferences-",
    "user-",
    "folder-",
    "application-",
    "system-",
    "utilities-",
    "text-",
    "audio-",
    "video-",
    "network-",
    "process-",
    "weather-",
    "mail-",
    "call-",
    "camera-",
    "battery-",
    "drive-",
    "input-",
    "printer-",
    "security-",
    "pan-",
    "zoom-",
    "help-",
)

CSS_CLASSES: set[str] = {
    "dim-label",
    "suggested-action",
    "destructive-action",
    "card",
    "flat",
    "pill",
    "accent",
    "heading",
    "title-1",
    "title-2",
    "title-3",
    "title-4",
    "body",
    "caption",
    "sidebar",
    "navigation-sidebar",
    "linked",
    "circular",
    "numeric",
    "monospace",
    "error",
    "warning",
    "success",
    "dense",
    "background",
    "boxed-list",
}

GOBJECT_SIGNALS: set[str] = {
    "clicked",
    "changed",
    "toggled",
    "response",
    "activate",
    "close-request",
    "destroy",
    "selection-changed",
    "row-activated",
    "drag-begin",
    "drag-end",
    "apply",
    "cancel",
}

LAYOUT_WORDS: set[str] = {
    "center",
    "start",
    "end",
    "fill",
    "baseline",
    "horizontal",
    "vertical",
}

EXCLUDED_CALLS: set[str] = {
    "Tool",
    "LogEntry",
    "DownloadJob",
    "ModItem",
    "DiagnosticEvent",
    "ModSnapshot",
    "ResolutionAction",
}


def is_likely_ui_prose(s: Any) -> bool:
    """Heuristic check for untranslated natural language strings in GUI calls."""
    if not isinstance(s, str):
        return False
    val = s.strip()
    if len(val) <= 1:
        return False
    # If the string contains markup tags (e.g. <span ...>, <small>, <b>), strip them to inspect actual enclosed text
    text_only = re.sub(r"<[^>]+>", "", val).strip()
    text_only = re.sub(r"\{[^{}]*\}", "", text_only).strip()
    if not text_only or not any(c.isalpha() for c in text_only):
        return False
    val = text_only
    if any(0xE000 <= ord(c) <= 0xF8FF for c in val) and len(val) == 1:
        return False
    if val.endswith("-symbolic") or val.endswith("-symbolic-ltr") or val.endswith("-symbolic-rtl"):
        return False
    if val.startswith(ICON_PREFIXES):
        return False
    if val in CSS_CLASSES or val in GOBJECT_SIGNALS or val in LAYOUT_WORDS:
        return False
    if "://" in val or val.startswith(("/", ".")):
        return False
    if any(
        val.endswith(ext)
        for ext in (".json", ".toml", ".py", ".png", ".svg", ".css", ".log", ".txt")
    ):
        return False
    if val.startswith("ui.") or val.startswith("core."):
        return False
    if re.match(r"^[A-Z0-9_]+$", val):
        return False
    if re.match(r"^[a-z0-9_]+$", val):
        return False
    if val.startswith("notify::"):
        return False
    if " " in val:
        return True
    if val[0].isupper() and any(c.islower() for c in val):
        return True
    return False


def scan_file_hardcoded_ui_strings(py_file: Path) -> list[HardcodedFinding]:
    """Inspect Python AST of a GUI file for untranslated user-facing strings."""
    source_text = py_file.read_text(encoding="utf-8")
    tree = ast.parse(source_text, filename=str(py_file))
    rel = str(py_file.relative_to(ROOT) if py_file.is_relative_to(ROOT) else py_file)

    lines = source_text.splitlines()
    findings: list[HardcodedFinding] = []

    def _has_i18n_ignore(lineno: int) -> bool:
        if 1 <= lineno <= len(lines):
            line_text = lines[lineno - 1]
            return "# i18n-ignore" in line_text or "# no-i18n" in line_text
        return False

    trans_funcs = {"translate", "translate_plural", "translate_markup", "t"}

    def _has_translated_expression(node: ast.JoinedStr) -> bool:
        # A translated interpolation does not localize surrounding literal prose.
        literal = "".join(str(v.value) for v in node.values if isinstance(v, ast.Constant))
        if is_likely_ui_prose(literal):
            return False
        return any(
            isinstance(sub, ast.Call)
            and (
                (isinstance(sub.func, ast.Name) and sub.func.id in trans_funcs)
                or (isinstance(sub.func, ast.Attribute) and sub.func.attr in trans_funcs)
            )
            for sub in ast.walk(node)
        )

    def _unwrap_arg(arg_node: ast.AST) -> ast.AST:
        """Unwrap safe_markup_escape(...) and safe_markup(...) if not wrapping translation."""
        if isinstance(arg_node, ast.Call):
            fn_name = None
            if isinstance(arg_node.func, ast.Name):
                fn_name = arg_node.func.id
            elif isinstance(arg_node.func, ast.Attribute):
                fn_name = arg_node.func.attr
            if fn_name in ("safe_markup_escape", "safe_markup") and arg_node.args:
                has_trans = any(
                    isinstance(sub, ast.Call)
                    and (
                        (isinstance(sub.func, ast.Name) and sub.func.id in trans_funcs)
                        or (isinstance(sub.func, ast.Attribute) and sub.func.attr in trans_funcs)
                    )
                    for sub in ast.walk(arg_node)
                )
                if not has_trans:
                    return _unwrap_arg(arg_node.args[0])
        return arg_node

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue

        lineno = getattr(node, "lineno", 0)
        if _has_i18n_ignore(lineno):
            continue

        # 1. Method calls: obj.set_title("...")
        if (
            isinstance(node.func, ast.Attribute)
            and node.func.attr in TARGET_UI_METHODS
            and node.args
        ):
            arg = _unwrap_arg(node.args[0])
            if isinstance(arg, ast.Constant) and is_likely_ui_prose(arg.value):
                findings.append(
                    HardcodedFinding(
                        file_rel=rel,
                        line=lineno,
                        context=f"{node.func.attr}(...)",
                        raw_string=str(arg.value),
                    )
                )
            elif isinstance(arg, ast.JoinedStr):
                has_trans = _has_translated_expression(arg)
                if not has_trans:
                    raw_str = "".join(
                        str(v.value) if isinstance(v, ast.Constant) else "{}" for v in arg.values
                    )
                    if is_likely_ui_prose(raw_str):
                        findings.append(
                            HardcodedFinding(
                                file_rel=rel,
                                line=lineno,
                                context=f"{node.func.attr}(f-string)",
                                raw_string=raw_str,
                            )
                        )

        # 2. Dialog response button label: dialog.add_response("cancel", "Cancel")
        if (
            isinstance(node.func, ast.Attribute)
            and node.func.attr == "add_response"
            and len(node.args) >= 2
        ):
            arg = node.args[1]
            if isinstance(arg, ast.Constant) and is_likely_ui_prose(arg.value):
                findings.append(
                    HardcodedFinding(
                        file_rel=rel,
                        line=lineno,
                        context="add_response(..., label)",
                        raw_string=str(arg.value),
                    )
                )

        # 3. Widget keyword arguments: Gtk.Label(label="...")
        fn_name = None
        if isinstance(node.func, ast.Name):
            fn_name = node.func.id
        elif isinstance(node.func, ast.Attribute):
            fn_name = node.func.attr

        if fn_name not in EXCLUDED_CALLS:
            for kw in node.keywords:
                if kw.arg in TARGET_UI_PROPS:
                    kw_val = _unwrap_arg(kw.value)
                    if isinstance(kw_val, ast.Constant) and is_likely_ui_prose(kw_val.value):
                        findings.append(
                            HardcodedFinding(
                                file_rel=rel,
                                line=lineno,
                                context=f"kwarg {kw.arg}=",
                                raw_string=str(kw_val.value),
                            )
                        )
                    elif isinstance(kw_val, ast.JoinedStr):
                        has_trans = _has_translated_expression(kw_val)
                        if not has_trans:
                            raw_str = "".join(
                                str(v.value) if isinstance(v, ast.Constant) else "{}"
                                for v in kw_val.values
                            )
                            if is_likely_ui_prose(raw_str):
                                findings.append(
                                    HardcodedFinding(
                                        file_rel=rel,
                                        line=lineno,
                                        context=f"kwarg {kw.arg}=f-string",
                                        raw_string=raw_str,
                                    )
                                )

        # 4. Positional constructor args: Gtk.Label("...")
        if fn_name in TARGET_UI_CLASSES and node.args:
            arg = node.args[0]
            if isinstance(arg, ast.Constant) and is_likely_ui_prose(arg.value):
                findings.append(
                    HardcodedFinding(
                        file_rel=rel,
                        line=lineno,
                        context=f"{fn_name}(...)",
                        raw_string=str(arg.value),
                    )
                )

        # 5. Class.new("..."): Toast.new, StringList.new
        if isinstance(node.func, ast.Attribute) and node.func.attr == "new" and node.args:
            val = node.func.value
            cls_name = (
                val.id
                if isinstance(val, ast.Name)
                else (val.attr if isinstance(val, ast.Attribute) else None)
            )
            if cls_name in TARGET_UI_CLASSES:
                arg = node.args[0]
                if isinstance(arg, ast.Constant) and is_likely_ui_prose(arg.value):
                    findings.append(
                        HardcodedFinding(
                            file_rel=rel,
                            line=lineno,
                            context=f"{cls_name}.new(...)",
                            raw_string=str(arg.value),
                        )
                    )
                elif isinstance(arg, ast.JoinedStr):
                    has_trans = _has_translated_expression(arg)
                    if not has_trans:
                        raw_str = "".join(
                            str(v.value) if isinstance(v, ast.Constant) else "{}"
                            for v in arg.values
                        )
                        if is_likely_ui_prose(raw_str):
                            findings.append(
                                HardcodedFinding(
                                    file_rel=rel,
                                    line=lineno,
                                    context=f"{cls_name}.new(f-string)",
                                    raw_string=raw_str,
                                )
                            )
            elif cls_name == "StringList":
                arg = node.args[0]
                if isinstance(arg, (ast.List, ast.Tuple)):
                    for el in arg.elts:
                        if isinstance(el, ast.Constant) and is_likely_ui_prose(el.value):
                            findings.append(
                                HardcodedFinding(
                                    file_rel=rel,
                                    line=lineno,
                                    context="StringList.new([...])",
                                    raw_string=str(el.value),
                                )
                            )

    if "plugins" in py_file.parts:
        findings.extend(
            HardcodedFinding(rel, line, "hook", value) for line, value in hook_literals(py_file)
        )
    return findings


def scan_hardcoded_ui_strings(target_path: Path) -> tuple[list[HardcodedFinding], int, list[str]]:
    """Return findings, files analyzed, and diagnostics for unreadable or invalid input."""
    findings: list[HardcodedFinding] = []
    errors: list[str] = []
    scanned = 0

    def walk_error(exc: OSError) -> None:
        errors.append(f"{exc.filename or target_path}: error: {exc.strerror or exc}")

    try:
        mode = target_path.stat().st_mode
    except OSError as exc:
        walk_error(exc)
        return findings, scanned, errors
    if stat.S_ISREG(mode):
        files = [target_path]
    elif stat.S_ISDIR(mode):
        files = sorted(
            Path(directory) / name
            for directory, _, names in os.walk(target_path, onerror=walk_error)
            for name in names
            if name.endswith(".py")
        )
    else:
        return findings, scanned, [f"{target_path}: error: Expected a regular file or directory"]

    for py_file in files:
        try:
            if not py_file.is_file():
                raise ValueError("Expected a regular Python file")
            findings.extend(scan_file_hardcoded_ui_strings(py_file))
        except SyntaxError as exc:
            location = f"{py_file}:{exc.lineno or 1}:{exc.offset or 1}"
            errors.append(f"{location}: error: {exc.msg}")
        except (OSError, UnicodeError, ValueError) as exc:
            errors.append(f"{py_file}: error: {exc}")
        else:
            scanned += 1
    return findings, scanned, errors


def print_hardcoded_findings(findings: list[HardcodedFinding], *, show_all: bool = False) -> None:
    """Render actionable locations consistently for audit and standalone lint."""
    by_file: dict[str, list[HardcodedFinding]] = {}
    for finding in findings:
        by_file.setdefault(finding.file_rel, []).append(finding)
    print(
        f"\nFound {len(findings)} untranslated UI string(s) across {len(by_file)} file(s):",
        file=sys.stderr,
    )
    for file_rel, items in sorted(by_file.items()):
        limit = len(items) if show_all else 5
        for item in items[:limit]:
            snippet = item.raw_string[:50] + "…" if len(item.raw_string) > 50 else item.raw_string
            print(
                f"{file_rel}:{item.line}: warning [{item.context}]: Untranslated UI string {snippet!r}",
                file=sys.stderr,
            )
        if len(items) > limit:
            print(f"{file_rel}: {len(items) - limit} more (use --show-all)", file=sys.stderr)


def report_hardcoded_scan(target: Path, *, show_all: bool) -> tuple[int, bool]:
    findings, scanned, errors = scan_hardcoded_ui_strings(target)
    plugins = target.parent / "configs/plugins"
    if target.name == "gui" and plugins.is_dir():
        extra, count, failures = scan_hardcoded_ui_strings(plugins)
        findings.extend(extra)
        scanned += count
        errors.extend(failures)
    for error in errors:
        print(error, file=sys.stderr)
    files_checked = f"{scanned} {'file' if scanned == 1 else 'files'} checked"
    if errors:
        print(
            f"Hardcoded UI string scan incomplete ({files_checked}, "
            f"{len(errors)} {'error' if len(errors) == 1 else 'errors'}).",
            file=sys.stderr,
        )
    if findings:
        print_hardcoded_findings(findings, show_all=show_all)
    elif not errors:
        print(f"✓ Zero untranslated hardcoded UI strings detected ({files_checked}).")
    return len(findings), bool(errors)


def cmd_lint_hardcoded(args: argparse.Namespace) -> int:
    gui_dir = Path(args.path) if hasattr(args, "path") and args.path else SRC_DIR / "gui"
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


def find_orphan_keys(
    src_dir: Path,
    catalog_path: Path | tuple[Path, ...] = DEFAULT_CATALOG,
    exclude_prefixes: tuple[str, ...] = (),
    *,
    require_complete: bool = False,
) -> list[str]:
    """Identify keys in translation catalog not referenced statically or dynamically in code."""
    paths = (catalog_path,) if isinstance(catalog_path, Path) else catalog_path
    cat_keys = set(load_catalog_entries(paths))

    if require_complete:
        clear_code_refs_cache()
    refs = extract_code_references(src_dir, cat_keys)
    incomplete = [
        ref
        for ref in refs
        if ref.ref_type == "scan_error"
        or (
            require_complete
            and ref.ref_type
            in {"warn_dynamic", "dynamic_exact", "dynamic_pattern", "dynamic_prefix"}
        )
    ]
    if incomplete:
        details = "; ".join(
            f"{ref.file_rel}:{ref.line}: {ref.error or ref.key}" for ref in incomplete
        )
        raise ValueError(f"Source analysis is incomplete: {details}")
    usage = usage_by_key(refs, cat_keys)
    return sorted(
        key for key, calls in usage.items() if not calls and not key.startswith(exclude_prefixes)
    )


def usage_by_key(refs: list[CodeReference], keys: set[str]) -> dict[str, list[CodeReference]]:
    usage: dict[str, list[CodeReference]] = {key: [] for key in keys}
    # The AST scanner already expands patterns and prefixes into individual keys.
    for ref in refs:
        if not ref.error and ref.ref_type != "warn_dynamic" and ref.key in usage:
            usage[ref.key].append(ref)
    return usage


def invariant_only(calls: list[CodeReference]) -> bool:
    return bool(calls) and all(call.invariant for call in calls)


def display_path(path: Path) -> str:
    return str(path.relative_to(ROOT)) if path.is_relative_to(ROOT) else str(path)


def cmd_inventory(args: argparse.Namespace) -> int:
    """Report English templates with all source locations, including legacy callers."""
    src = Path(args.path) if args.path else SRC_DIR
    owner = args.owner
    if args.plugin:
        owner = f"plugin:{args.plugin}"
    if args.workflow:
        owner = f"workflow:{args.workflow}"
    try:
        entries, sources = catalog_entries_and_sources(read_catalog_paths(args.file, src))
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
        scope = scope or ("legacy" if catalog == DEFAULT_PLUGIN_CATALOG else "app")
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
    catalog_path = Path(args.file) if args.file else DEFAULT_CATALOG
    src_path = Path(args.path) if hasattr(args, "path") and args.path else SRC_DIR
    prune = getattr(args, "prune", False)

    exclusions: list[str] = []
    if hasattr(args, "exclude_prefix") and args.exclude_prefix:
        exclusions.extend(args.exclude_prefix)

    try:
        catalog_snapshot = catalog_path.read_bytes() if prune else b""
        orphans = find_orphan_keys(
            src_path,
            catalog_path if prune else read_catalog_paths(args.file, src_path),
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
            cat_data = load_catalog(catalog_path)
            pruned_count = 0
            for o in reviewed:
                if delete_nested(cat_data, o):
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
            save_catalog_atomic(catalog_path, cat_data)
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
    src_dir = Path(args.path) if getattr(args, "path", None) else SRC_DIR
    owner_filter = _resolve_owner_filter(args)
    try:
        catalog_paths = read_catalog_paths(args.file, src_dir)
    except (OSError, ValueError) as exc:
        print(exc, file=sys.stderr)
        return 1

    if owner_filter is not None and not any(
        catalog_owner(path) == owner_filter for path in catalog_paths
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
        locale_codes = discover_locales(catalog_paths)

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

    master_path = Path(args.file) if args.file else DEFAULT_CATALOG
    translations_dir = master_path.parent
    try:
        master_data = load_catalog(master_path)
    except Exception as e:
        print(f"Error loading master catalog {master_path}: {e}", file=sys.stderr)
        return 1

    master_flat = dict(flatten_catalog(master_data))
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
            target_data = load_catalog(tf)
        except Exception as e:
            print(f"Error reading {tf.name}: {e}", file=sys.stderr)
            result = 1
            continue

        target_flat = dict(flatten_catalog(target_data, master_keys=master_keys))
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


def cmd_audit(args: argparse.Namespace) -> int:
    """Run all i18n checks (validate, check-params, lint-hardcoded, find-orphans) in a single unified gate."""
    src_path = Path(args.path) if hasattr(args, "path") and args.path else SRC_DIR
    catalog_paths = read_catalog_paths(args.file, src_path)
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
                owner = catalog_owner(master)
                for meta_file in sorted(meta_dir.glob("*.json")):
                    if not meta_file.is_file() or meta_file.name == ALIASES_FILENAME:
                        continue
                    metadata_checked = True
                    try:
                        load_review_metadata(
                            meta_file,
                            expected_locale=meta_file.stem,
                            expected_owner=owner,
                        )
                    except ValueError as exc:
                        extra_issues.append(f"{meta_file}: {exc}")
                        print(f"  ✗ {meta_file}: {exc}", file=sys.stderr)
        for sync_file, loader in (
            (migrations_path(DEFAULT_CATALOG), load_migrations),
            (checkpoint_path(DEFAULT_CATALOG), load_checkpoint),
        ):
            if sync_file.is_file():
                metadata_checked = True
                try:
                    loader(sync_file)
                except (ValueError, SyncError) as exc:
                    extra_issues.append(f"{sync_file}: {exc}")
                    print(f"  ✗ {sync_file}: {exc}", file=sys.stderr)
        projection_base = (
            os.environ.get("I18N_BASE_REF") if src_path.resolve() == SRC_DIR.resolve() else None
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
            ROOT / "docs" if src_path.resolve() == SRC_DIR.resolve() else src_path.parent / "docs"
        )
        if (docs_dir / "terminology.yaml").is_file() and (
            src_path.resolve() == SRC_DIR.resolve() or (docs_dir / "terminology").is_dir()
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


if __name__ == "__main__":
    sys.exit(main())
