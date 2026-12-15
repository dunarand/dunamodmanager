#!/usr/bin/env python3
"""
i18n.py — Token-efficient CLI and management tool for translation catalogs.

Provides sub-commands to search, inspect, update, merge, and validate
nested JSON catalogs in src/dunamodmanager/translations/. The default audit checks
both en-US.json and game_plugins/en-US.json. Use --file to edit a specific catalog.

Usage:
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
import json
import os
import re
import stat
import string
import sys
import tempfile
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CATALOG = ROOT / "src" / "dunamodmanager" / "translations" / "en-US.json"
DEFAULT_PLUGIN_CATALOG = DEFAULT_CATALOG.parent / "game_plugins" / DEFAULT_CATALOG.name
SRC_DIR = ROOT / "src" / "dunamodmanager"
PLURAL_CATEGORIES = {"zero", "one", "two", "few", "many", "other"}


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

    tmp_name = None
    try:
        with tempfile.NamedTemporaryFile("w", dir=dir_name, delete=False, encoding="utf-8") as tmp:
            tmp_name = tmp.name
            tmp.write(serialized)
            tmp.flush()
            os.fsync(tmp.fileno())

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
        if (
            isinstance(v, dict)
            and not PLURAL_CATEGORIES.intersection(v)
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
            flattened = flatten_catalog(load_catalog(path), master_keys=master_keys)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{path}:{exc.lineno}:{exc.colno}: error: {exc.msg}") from exc
        except (OSError, ValueError) as exc:
            raise ValueError(f"{path}: error: {exc}") from exc
        for key, value in flattened:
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


def read_catalog_paths(file: str | None) -> tuple[Path, ...]:
    return (Path(file),) if file else (DEFAULT_CATALOG, DEFAULT_PLUGIN_CATALOG)


def locale_entry_problem(value: Any, master_value: Any) -> str | None:
    if isinstance(master_value, dict) and not isinstance(value, dict):
        return "expects a plural object matching the master catalog"
    if isinstance(master_value, str) and not isinstance(value, str):
        return "expects a string matching the master catalog"
    if isinstance(value, dict) and "other" not in value:
        return "plural object is missing the 'other' variant"
    return None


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
            val = json.loads(raw_val)
        except json.JSONDecodeError as exc:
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
        incoming = json.loads(content)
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
    dict_tuple_first_items: dict[str, list[str]] = {}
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
                tuple_0_vals = []
                for v in node.value.values:
                    if (
                        isinstance(v, ast.Tuple)
                        and v.elts
                        and isinstance(v.elts[0], ast.Constant)
                        and isinstance(v.elts[0].value, str)
                    ):
                        tuple_0_vals.append(v.elts[0].value)
                if tuple_0_vals:
                    dict_tuple_first_items[target_name] = tuple_0_vals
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
                    candidates = []
                    if fn in unpacked_vars:
                        coll_name, _idx = unpacked_vars[fn]
                        candidates = dict_tuple_first_items.get(coll_name, [])

                    if not candidates:
                        for pool in (dict_tuple_first_items, list_constants):
                            if fn in pool:
                                candidates = pool[fn]
                                break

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


def _plugin_translation_references(path: Path, display_fields: set[str]) -> list[CodeReference]:
    """Find literal catalog references in bundled plugin display text."""
    try:
        root = yaml.compose(path.read_text(encoding="utf-8"), Loader=yaml.SafeLoader)
    except (OSError, UnicodeError, yaml.YAMLError) as exc:
        return [CodeReference("", str(path), 0, "", "scan_error", error=str(exc))]

    refs: list[CodeReference] = []
    pending = [root]
    seen: set[yaml.Node] = set()
    while pending:
        node = pending.pop()
        if node is None or node in seen:
            continue
        seen.add(node)
        if isinstance(node, yaml.SequenceNode):
            pending.extend(node.value)
        elif isinstance(node, yaml.MappingNode):
            for key, value in node.value:
                pending.append(value)
                if (
                    isinstance(key, yaml.ScalarNode)
                    and key.value in display_fields
                    and isinstance(value, yaml.ScalarNode)
                    and value.value.startswith("i18n:")
                ):
                    refs.append(
                        CodeReference(
                            key=value.value.removeprefix("i18n:"),
                            file_rel=str(path),
                            line=value.start_mark.line + 1,
                            func_name="translate_config_text",
                            ref_type="static",
                        )
                    )
    return refs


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
        # Skip the i18n engine implementation itself
        if py_file.is_relative_to(i18n_framework_dir):
            continue
        all_refs.extend(extract_file_translation_references(py_file, catalog_keys))

    plugins_dir = src_dir / "configs" / "plugins"
    fields_by_file = {
        "troubleshoot.yaml": {"title", "description", "label", "text"},
        "troubleshooting.yaml": {"title", "description", "label", "text"},
        "tools.yaml": {"name", "description"},
    }
    for filename, display_fields in fields_by_file.items():
        for path in sorted(plugins_dir.rglob(filename)):
            all_refs.extend(_plugin_translation_references(path, display_fields))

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


def format_fields(template: str, depth: int = 0) -> set[str]:
    """Validate format grammar and collect root keyword names, including specs."""
    if depth > 1:
        raise ValueError("Format specification nesting exceeds str.format's supported depth")
    fields: set[str] = set()
    for _, field, spec, conversion in string.Formatter().parse(template):
        if field is None:
            continue
        if conversion not in (None, "s", "r", "a"):
            raise ValueError(f"Unsupported format conversion: {conversion}")
        access = re.fullmatch(r"(?P<root>[^.\[]+)(?:\.[^.\[]+|\[[^\]]+\])*", field)
        if access is None:
            raise ValueError(f"Invalid format field access: {field}")
        root = access.group("root")
        if root.isdecimal():
            raise ValueError("Translation placeholders must use named keyword arguments")
        fields.add(root)
        if spec:
            fields.update(format_fields(spec, depth + 1))
    return fields


def markup_error(template: str) -> str | None:
    """Validate XML structure and supported Pango/label elements without GI."""
    if not re.search(r"</?[A-Za-z]|<!", template):
        return None
    allowed = {"b", "big", "i", "s", "sub", "sup", "small", "tt", "u", "span", "a"}
    if "<!" in template:
        return "Markup declarations are not supported"
    try:
        root = ET.fromstring(f"<markup>{template}</markup>")
    except ET.ParseError as exc:
        return str(exc)
    for element in root.iter():
        if element is not root and element.tag not in allowed:
            return f"Unsupported markup element <{element.tag}>"
    return None


def cmd_validate(args: argparse.Namespace) -> int:
    try:
        entries, sources = catalog_entries_and_sources(read_catalog_paths(args.file))
    except (OSError, ValueError) as exc:
        print(exc, file=sys.stderr)
        return 1

    catalog_keys = set(entries)
    errors = 0

    # 1. Check actual format grammar, including plural variants.
    for k, v in entries.items():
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
        src_dir = Path(args.path) if hasattr(args, "path") and args.path else SRC_DIR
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

    # 1. Check locale structure and catalog markup
    for k, v in cat_entries.items():
        if master_path is not None:
            if k not in master_entries:
                issues.append(
                    f"Error [UNKNOWN-KEY] {sources[k]}: Catalog key '{k}' is absent from the master catalog"
                )
            if problem := locale_entry_problem(v, master_entries.get(k)):
                issues.append(f"Error [LOCALE-STRUCTURE] {sources[k]}: Catalog key '{k}' {problem}")
        templates = v.values() if isinstance(v, dict) else (v,)
        for tmpl in templates:
            if not isinstance(tmpl, str):
                continue
            invalid_markup = markup_error(tmpl)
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

    count, issues = check_translation_contracts(src_path, read_catalog_paths(args.file))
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


DEFAULT_DYNAMIC_EXCLUSIONS: tuple[str, ...] = (
    "ui.common.",
    "ui.preferences.general.columns.",
    "ui.preferences.behavior.updates.unit_",
    "ui.activity_feed.categories.",
    "ui.library.filter.groups.",
    "ui.library.columns.",
)


def find_orphan_keys(
    src_dir: Path,
    catalog_path: Path | tuple[Path, ...] = DEFAULT_CATALOG,
    exclude_prefixes: tuple[str, ...] = DEFAULT_DYNAMIC_EXCLUSIONS,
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
    referenced_keys: set[str] = set()
    dynamic_regexes: list[re.Pattern[str]] = []
    dynamic_prefixes: list[str] = []

    for ref in refs:
        if ref.ref_type in ("static", "dynamic_exact", "annotated"):
            referenced_keys.add(ref.key)
        elif ref.ref_type == "dynamic_pattern":
            try:
                dynamic_regexes.append(re.compile(ref.key))
            except Exception:
                pass
        elif ref.ref_type == "dynamic_prefix":
            dynamic_prefixes.append(ref.key.rstrip("*"))

    orphans: list[str] = []
    for k in sorted(cat_keys):
        if k in referenced_keys:
            continue
        if any(rx.match(k) for rx in dynamic_regexes):
            continue
        if any(k.startswith(pfx) for pfx in dynamic_prefixes):
            continue
        if any(k.startswith(excl) for excl in exclude_prefixes):
            continue
        orphans.append(k)

    return orphans


def cmd_find_orphans(args: argparse.Namespace) -> int:
    catalog_path = Path(args.file) if args.file else DEFAULT_CATALOG
    src_path = Path(args.path) if hasattr(args, "path") and args.path else SRC_DIR
    prune = getattr(args, "prune", False)

    exclusions = list(DEFAULT_DYNAMIC_EXCLUSIONS)
    if hasattr(args, "exclude_prefix") and args.exclude_prefix:
        exclusions.extend(args.exclude_prefix)

    try:
        catalog_snapshot = catalog_path.read_bytes() if prune else b""
        orphans = find_orphan_keys(
            src_path,
            catalog_path if prune else read_catalog_paths(args.file),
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


def cmd_status(args: argparse.Namespace) -> int:
    """Report translation completion status and coverage percentage for locales."""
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
    catalog_paths = read_catalog_paths(args.file)
    src_path = Path(args.path) if hasattr(args, "path") and args.path else SRC_DIR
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
    exclusions = list(DEFAULT_DYNAMIC_EXCLUSIONS)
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
    if not args.file:
        for master in catalog_paths:
            for path in sorted(master.parent.glob("*.json")):
                if path.is_file() and path != master and not path.name.startswith("."):
                    locales.setdefault(path.name, []).append(path)
        if locales:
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
                    print(f"  ✓ {name}: All translation contracts and parameters are valid")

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
    if locales:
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

    p_val = subparsers.add_parser(
        "validate", help="Validate catalog syntax and check code references"
    )
    p_val.add_argument(
        "--path",
        help="Path to source directory to scan (default: src/dunamodmanager)",
    )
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
        help="Report translation completion status and coverage percentage for locales",
    )
    p_status.add_argument(
        "locale", nargs="?", help="Locale code (e.g. de-DE) or path to JSON catalog"
    )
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
