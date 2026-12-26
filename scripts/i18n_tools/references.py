"""Extract translation usage from source and plugin definitions."""

from __future__ import annotations

import ast
import os
import re
from dataclasses import dataclass
from pathlib import Path

import yaml

from scripts.plugin_messages import SCHEMAS, display_fields

from . import catalog as catalogs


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
        rel = str(py_file.relative_to(catalogs.ROOT))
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
        ref.owner = catalogs.plugin_owner(path.parent)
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
        catalog_keys = set(catalogs.load_catalog_entries(catalogs.read_catalog_paths(None)))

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


def find_orphan_keys(
    src_dir: Path,
    catalog_path: Path | tuple[Path, ...] = catalogs.DEFAULT_CATALOG,
    exclude_prefixes: tuple[str, ...] = (),
    *,
    require_complete: bool = False,
) -> list[str]:
    """Identify keys in translation catalog not referenced statically or dynamically in code."""
    paths = (catalog_path,) if isinstance(catalog_path, Path) else catalog_path
    cat_keys = set(catalogs.load_catalog_entries(paths))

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
    return str(path.relative_to(catalogs.ROOT)) if path.is_relative_to(catalogs.ROOT) else str(path)
