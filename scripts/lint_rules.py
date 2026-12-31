#!/usr/bin/env python3
"""
Custom architectural & safety linter for dunamodmanager.
Enforces domain rules, GTK4 markup hygiene, anti-hardcoding patterns,
exception handling safety, zero-production-shim policy, frontend/backend separation,
and utility centralization.
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import sys
import xml.etree.ElementTree as ET
from collections.abc import Iterator, Mapping
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = ROOT / "src" / "dunamodmanager"
TESTS_DIR = ROOT / "tests"
BASELINE_FILE = Path(__file__).resolve().parent / "debt_baseline.json"

Source = tuple[str, ast.AST | None, Exception | None]


@dataclass
class ScanSnapshot:
    files: dict[Path, tuple[Path, ...]] = field(default_factory=dict)
    sources: dict[Path, Source] = field(default_factory=dict)
    aliases: dict[Path, dict[str, str]] = field(default_factory=dict)


_SCAN = ContextVar[ScanSnapshot | None]("scan_snapshot", default=None)


def python_files(root: Path, *, test_modules: bool = False) -> Iterator[Path]:
    snapshot = _SCAN.get()
    if snapshot is None:
        files = root.rglob("*.py")
    else:
        if root not in snapshot.files:
            snapshot.files[root] = tuple(root.rglob("*.py"))
        files = iter(snapshot.files[root])
    return (path for path in files if path.name.startswith("test_")) if test_modules else files


def get_file_ast(py_file: Path) -> Source:
    """Reuse the same source and AST across checks within one lint invocation."""
    snapshot = _SCAN.get()
    if snapshot is not None and py_file in snapshot.sources:
        return snapshot.sources[py_file]
    content = ""
    try:
        content = py_file.read_text(encoding="utf-8")
        result: Source = (content, ast.parse(content, filename=str(py_file)), None)
    except (OSError, UnicodeError, SyntaxError, ValueError) as error:
        result = (content, None, error)
    if snapshot is not None:
        snapshot.sources[py_file] = result
    return result


def load_baseline() -> dict[str, Any]:
    """Load and validate explicit debt exemptions; configuration errors are fatal."""
    data = json.loads(BASELINE_FILE.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("Debt baseline must be a JSON object")
    list_keys = {
        "swallowed_exceptions",
        "production_shims",
        "xdg_open_calls",
        "duplicate_helpers",
        "zero_assert_tests",
        "cosmetic_gui_tests",
        "mock_explosions",
        "test_sleeps",
        "sys_modules_lookups",
        "glib_idle_hazards",
    }
    result: dict[str, Any] = {}
    for key, value in data.items():
        if key == "max_best_effort_tags":
            if type(value) is not int or value < 0:
                raise ValueError("max_best_effort_tags must be a nonnegative integer")
            result[key] = value
        elif key in list_keys:
            if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
                raise ValueError(f"{key} must be a list of strings")
            result[key] = set(value)
        else:
            raise ValueError(f"Unknown debt baseline field: {key}")
    return result


def get_rel(p: Path) -> str:
    """Format path relative to repository root."""
    try:
        return str(p.relative_to(ROOT))
    except ValueError:
        return str(p)


_ALLOWED_PANGO_TAGS = frozenset(
    {"b", "big", "i", "s", "sub", "sup", "small", "tt", "u", "span", "a"}
)
_DEFAULT_CATALOG_PATH = SRC_DIR / "translations" / "en-US.json"


def _flatten_catalog_strings(node: Any, prefix: str = "") -> dict[str, str]:
    """Flatten nested translation catalog dicts into dotted-key -> string entries."""
    result: dict[str, str] = {}
    if isinstance(node, dict):
        for key, value in node.items():
            full = f"{prefix}.{key}" if prefix else str(key)
            if isinstance(value, str):
                result[full] = value
            elif isinstance(value, dict):
                result.update(_flatten_catalog_strings(value, full))
    return result


def _load_catalog_strings(catalog_path: Path | None = None) -> dict[str, str]:
    """Load flattened English catalog strings, or empty dict if unavailable."""
    path = catalog_path or _DEFAULT_CATALOG_PATH
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError, UnicodeError, ValueError:
        return {}
    return _flatten_catalog_strings(data)


def _invalid_pango_markup_reason(text: str) -> str | None:
    """Return an error reason if *text* is not valid Pango XML markup."""
    if "<!" in text:
        return "markup declarations are not supported"
    try:
        root = ET.fromstring(f"<markup>{text}</markup>")
    except ET.ParseError as exc:
        return str(exc)
    for element in root.iter():
        if element is not root and element.tag not in _ALLOWED_PANGO_TAGS:
            return f"unsupported markup element <{element.tag}>"
    return None


def check_node_markup_safety(
    py_file: Path | str,
    tree: ast.AST,
    catalog: Mapping[str, str] | None = None,
) -> list[str]:
    """Check supported markup calls; this is not general interprocedural taint analysis."""
    errors: list[str] = []
    parents = {child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}

    def scope(node: ast.AST, *, class_only: bool = False) -> ast.AST:
        while node in parents:
            node = parents[node]
            if isinstance(node, ast.ClassDef) or (
                not class_only and isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            ):
                return node
        return tree

    scope_assignments: dict[tuple[ast.AST, str], list[tuple[int, ast.AST]]] = {}
    for candidate in ast.walk(tree):
        if isinstance(candidate, ast.Assign):
            cand_scope = scope(candidate)
            lineno = getattr(candidate, "lineno", 0)
            for target in candidate.targets:
                if isinstance(target, ast.Name):
                    scope_assignments.setdefault((cand_scope, target.id), []).append(
                        (lineno, candidate.value)
                    )
        elif (
            isinstance(candidate, ast.AnnAssign)
            and isinstance(candidate.target, ast.Name)
            and candidate.value is not None
        ):
            cand_scope = scope(candidate)
            lineno = getattr(candidate, "lineno", 0)
            scope_assignments.setdefault((cand_scope, candidate.target.id), []).append(
                (lineno, candidate.value)
            )

    def safe(value: ast.AST, sink: ast.AST, seen: frozenset[str] = frozenset()) -> bool:
        if isinstance(value, ast.Constant):
            return True
        if isinstance(value, ast.Call):
            name = getattr(value.func, "id", getattr(value.func, "attr", ""))
            return name in {
                "safe_markup_escape",
                "markup_escape_text",
                "translate_markup",
                "safe_markup",
                "int",
                "float",
            }
        if isinstance(value, ast.JoinedStr):
            return all(
                not isinstance(part, ast.FormattedValue) or safe(part.value, sink, seen)
                for part in value.values
            )
        if isinstance(value, ast.IfExp):
            return all(safe(branch, sink, seen) for branch in _iter_branches(value))
        if isinstance(value, ast.Name) and value.id not in seen:
            sink_lineno = getattr(sink, "lineno", 0)
            assignments = [
                rhs
                for lineno, rhs in scope_assignments.get((scope(sink), value.id), ())
                if lineno < sink_lineno
            ]
            return bool(assignments) and all(
                safe(item, sink, seen | {value.id}) for item in assignments
            )
        return False

    def _widget_key(expr: ast.AST, node: ast.AST) -> tuple[ast.AST, str] | None:
        if isinstance(expr, ast.Name):
            return scope(node), expr.id
        if (
            isinstance(expr, ast.Attribute)
            and isinstance(expr.value, ast.Name)
            and expr.value.id == "self"
        ):
            owner = scope(node, class_only=True)
            if not isinstance(owner, ast.ClassDef):
                owner = scope(node)
            return owner, f"self.{expr.attr}"
        return None

    def _is_false_const(expr: ast.AST) -> bool:
        return isinstance(expr, ast.Constant) and expr.value is False

    def _iter_branches(expr: ast.AST) -> Iterator[ast.AST]:
        if isinstance(expr, ast.IfExp):
            yield from _iter_branches(expr.body)
            yield from _iter_branches(expr.orelse)
        else:
            yield expr

    def _is_escaped_expr(value: ast.AST, sink: ast.AST, seen: frozenset[str] = frozenset()) -> bool:
        if isinstance(value, ast.Call):
            called = getattr(value.func, "id", getattr(value.func, "attr", ""))
            return called in {"safe_markup_escape", "markup_escape_text"}
        if isinstance(value, ast.IfExp):
            return _is_escaped_expr(value.body, sink, seen) or _is_escaped_expr(
                value.orelse, sink, seen
            )
        if isinstance(value, ast.Name) and value.id not in seen:
            sink_lineno = getattr(sink, "lineno", 0)
            for lineno, rhs in scope_assignments.get((scope(sink), value.id), ()):
                if lineno < sink_lineno and _is_escaped_expr(rhs, sink, seen | {value.id}):
                    return True
        return False

    pref_group_types = {"PreferencesGroup"}
    pref_row_types = {
        "PreferencesRow",
        "ActionRow",
        "ExpanderRow",
        "SwitchRow",
        "EntryRow",
        "ComboRow",
        "SpinRow",
        "PasswordEntryRow",
    }
    pref_markup_types = pref_group_types | pref_row_types

    # Instance attributes are shared by methods. Local widget names stay local.
    markup_widget_sites: dict[tuple[ast.AST, str], ast.Assign | ast.AnnAssign] = {}
    plain_override_sites: dict[tuple[ast.AST, str], ast.Call] = {}

    for node in ast.walk(tree):
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            rhs = node.value
            if isinstance(rhs, ast.Call):
                called = getattr(rhs.func, "id", getattr(rhs.func, "attr", ""))
                if called in pref_markup_types:
                    has_plain_kw = called in pref_row_types and any(
                        kw.arg == "use_markup" and _is_false_const(kw.value) for kw in rhs.keywords
                    )
                    if not has_plain_kw:
                        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                        for tgt in targets:
                            widget = _widget_key(tgt, node)
                            if widget is not None:
                                prev = markup_widget_sites.get(widget)
                                if prev is None or node.lineno < prev.lineno:
                                    markup_widget_sites[widget] = node
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "set_use_markup"
            and node.args
            and _is_false_const(node.args[0])
        ):
            widget = _widget_key(node.func.value, node)
            if widget is not None:
                prev = plain_override_sites.get(widget)
                if prev is None or node.lineno < prev.lineno:
                    plain_override_sites[widget] = node

    def _check_markup_value(
        target: ast.AST,
        sink: ast.Call,
        sink_label: str,
        *,
        check_dynamic_fstr: bool = True,
        allow_static_translate: bool = True,
    ) -> None:
        if any(
            isinstance(part, ast.Constant)
            and isinstance(part.value, str)
            and re.search(r"<\s*/?\s*code(\s+[^>]*)?>", part.value, re.IGNORECASE)
            for part in ast.walk(target)
        ):
            errors.append(
                f"{py_file}:{sink.lineno}: Invalid Pango tag '<code>'/'</code>' in {sink_label}. Pango XML requires '<tt>' instead of '<code>'."
            )
        for branch in _iter_branches(target):
            if check_dynamic_fstr and isinstance(branch, ast.JoinedStr):
                for part in branch.values:
                    if isinstance(part, ast.FormattedValue) and not safe(part.value, sink):
                        errors.append(
                            f"{py_file}:{sink.lineno}: Unescaped variable '{ast.unparse(part.value)}' inside {sink_label}. Use safe_markup_escape() or translate_markup()."
                        )
            elif isinstance(branch, ast.Call):
                called = getattr(branch.func, "id", getattr(branch.func, "attr", ""))
                if called == "translate":
                    if not allow_static_translate or branch.keywords or len(branch.args) > 1:
                        errors.append(
                            f"{py_file}:{sink.lineno}: {sink_label} with unescaped translate(...) detected. Use translate_markup(...) or a plain-text helper."
                        )
                    elif (
                        catalog
                        and len(branch.args) == 1
                        and isinstance(branch.args[0], ast.Constant)
                        and isinstance(branch.args[0].value, str)
                    ):
                        key = branch.args[0].value
                        catalog_text = catalog.get(key)
                        if catalog_text is not None:
                            markup_err = _invalid_pango_markup_reason(catalog_text)
                            if markup_err is not None:
                                errors.append(
                                    f"{py_file}:{sink.lineno}: {sink_label} uses translate('{key}') with invalid Pango markup ({markup_err}). Use safe_markup_escape() or a plain-text widget."
                                )

    # Track same-module helper functions that forward a parameter directly to a markup sink.
    helper_param_sinks: dict[str, list[tuple[int, str, str, bool]]] = {}

    def _record_helper_sink(
        target: ast.AST,
        sink: ast.Call,
        sink_label: str,
        *,
        allow_static_translate: bool,
    ) -> None:
        if not isinstance(target, ast.Name):
            return
        fn = scope(sink)
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            return
        pos_args = [arg.arg for arg in fn.args.posonlyargs] + [arg.arg for arg in fn.args.args]
        if target.id not in pos_args:
            return
        idx = pos_args.index(target.id)
        helper_param_sinks.setdefault(fn.name, []).append(
            (idx, target.id, f"{fn.name}({target.id}=...) -> {sink_label}", allow_static_translate)
        )

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        name = getattr(node.func, "id", getattr(node.func, "attr", ""))

        # 1. Flag safe_markup_escape / markup_escape_text nested inside translate_markup(...)
        if name == "translate_markup":
            for kw in node.keywords:
                if _is_escaped_expr(kw.value, node):
                    errors.append(
                        f"{py_file}:{node.lineno}: Double-escaping detected in translate_markup({kw.arg}={ast.unparse(kw.value)}). translate_markup() already escapes arguments; pass raw values."
                    )
            continue

        # 2. Check Adw.PreferencesGroup / Adw.PreferencesRow constructors
        if name in pref_markup_types:
            if name in pref_row_types and any(
                kw.arg == "use_markup" and _is_false_const(kw.value) for kw in node.keywords
            ):
                continue
            checked_kwargs = (
                {"title", "description"} if name in pref_group_types else {"title", "subtitle"}
            )
            for kw in node.keywords:
                if kw.arg in checked_kwargs:
                    sink_label = f"{name}({kw.arg}=...)"
                    _check_markup_value(
                        kw.value,
                        node,
                        sink_label,
                        allow_static_translate=True,
                    )
                    _record_helper_sink(
                        kw.value,
                        node,
                        sink_label,
                        allow_static_translate=True,
                    )
            continue

        # 3. Check .set_title / .set_subtitle on markup-enabled widgets
        if name in {"set_title", "set_subtitle"} and isinstance(node.func, ast.Attribute):
            widget = _widget_key(node.func.value, node)
            if widget is not None:
                created = markup_widget_sites.get(widget)
                plain = plain_override_sites.get(widget)
                sink_scope = scope(node)
                plain_scope = scope(plain) if plain is not None else None
                plain_before_sink = plain is not None and (
                    plain.lineno <= node.lineno
                    if plain_scope is sink_scope
                    else getattr(plain_scope, "name", None) == "__init__"
                )
                if (
                    created is not None
                    and (scope(created) is not sink_scope or created.lineno <= node.lineno)
                    and not plain_before_sink
                ):
                    arg_kw = "title" if name == "set_title" else "subtitle"
                    target = (
                        node.args[0]
                        if node.args
                        else next((kw.value for kw in node.keywords if kw.arg == arg_kw), None)
                    )
                    if target is not None:
                        sink_label = f"{name}(...)"
                        _check_markup_value(
                            target,
                            node,
                            sink_label,
                            allow_static_translate=True,
                        )
                        _record_helper_sink(
                            target,
                            node,
                            sink_label,
                            allow_static_translate=True,
                        )
            continue

        if name not in {"set_markup", "set_description", "safe_markup"}:
            continue
        keywords = {
            "set_markup": {"str", "markup"},
            "set_description": {"desc", "description"},
            "safe_markup": {"template"},
        }
        target = (
            node.args[0]
            if node.args
            else next((kw.value for kw in node.keywords if kw.arg in keywords[name]), None)
        )
        if target is None:
            continue
        if any(
            isinstance(part, ast.Constant)
            and isinstance(part.value, str)
            and re.search(r"<\s*/?\s*code(\s+[^>]*)?>", part.value, re.IGNORECASE)
            for part in ast.walk(target)
        ):
            errors.append(
                f"{py_file}:{node.lineno}: Invalid Pango tag '<code>'/'</code>' in {name}(...). Pango XML requires '<tt>' instead of '<code>'."
            )
        if name == "safe_markup":
            continue
        for branch in _iter_branches(target):
            if isinstance(branch, ast.JoinedStr):
                for part in branch.values:
                    if isinstance(part, ast.FormattedValue) and not safe(part.value, node):
                        errors.append(
                            f"{py_file}:{node.lineno}: Unescaped variable '{ast.unparse(part.value)}' inside {name}(f'...'). Use safe_markup_escape() or translate_markup()."
                        )
            elif isinstance(branch, ast.Call):
                called = getattr(branch.func, "id", getattr(branch.func, "attr", ""))
                if called == "translate" and (
                    name == "set_markup" or branch.keywords or len(branch.args) > 1
                ):
                    errors.append(
                        f"{py_file}:{node.lineno}: {name}(translate(...)) detected. Use translate_markup(...) for dynamic markup."
                    )
    # Check same-module call sites to helper functions that forward parameters to markup sinks.
    if helper_param_sinks:
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            called_name = getattr(node.func, "id", getattr(node.func, "attr", ""))
            if called_name not in helper_param_sinks:
                continue
            for idx, param_name, sink_label, allow_static in helper_param_sinks[called_name]:
                arg_val: ast.AST | None = None
                if idx < len(node.args):
                    arg_val = node.args[idx]
                else:
                    arg_val = next(
                        (kw.value for kw in node.keywords if kw.arg == param_name),
                        None,
                    )
                if arg_val is not None:
                    _check_markup_value(
                        arg_val,
                        node,
                        sink_label,
                        allow_static_translate=allow_static,
                    )
    return errors


def check_gtk_markup_safety() -> list[str]:
    """Ensures dynamic variables in markup sinks are escaped and valid Pango tags are used."""
    errors = []
    gui_dir = SRC_DIR / "gui"
    if not gui_dir.exists():
        return errors

    markup_tokens = (
        "set_markup",
        "set_description",
        "safe_markup",
        "translate_markup",
        "PreferencesGroup",
        "PreferencesRow",
        "ActionRow",
        "ExpanderRow",
        "SwitchRow",
        "EntryRow",
        "ComboRow",
        "SpinRow",
        "PasswordEntryRow",
    )
    catalog = _load_catalog_strings()
    for py_file in python_files(gui_dir):
        content, tree, err = get_file_ast(py_file)
        if err is not None or tree is None:
            errors.append(f"{py_file}: Failed to parse AST: {err}")
            continue
        if not any(token in content for token in markup_tokens):
            continue
        errors.extend(check_node_markup_safety(py_file, tree, catalog=catalog))
    return errors


def _import_aliases(tree: ast.AST, py_file: Path | None = None) -> dict[str, str]:
    snapshot = _SCAN.get()
    if snapshot is not None and py_file is not None and py_file in snapshot.aliases:
        return snapshot.aliases[py_file]
    aliases = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                aliases[alias.asname or alias.name.split(".")[0]] = (
                    alias.name if alias.asname else alias.name.split(".")[0]
                )
        elif isinstance(node, ast.ImportFrom) and not node.level:
            for alias in node.names:
                aliases[alias.asname or alias.name] = f"{node.module}.{alias.name}"
    if snapshot is not None and py_file is not None:
        snapshot.aliases[py_file] = aliases
    return aliases


def _qualified_name(node: ast.AST, aliases: dict[str, str]) -> str:
    if isinstance(node, ast.Name):
        return aliases.get(node.id, node.id)
    if isinstance(node, ast.Attribute):
        return f"{_qualified_name(node.value, aliases)}.{node.attr}"
    return ""


def _walk_scope(node: ast.AST) -> Iterator[ast.AST]:
    """Walk executable blocks without entering newly defined scopes."""
    yield node
    for child in ast.iter_child_nodes(node):
        if not isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            yield from _walk_scope(child)


def check_no_blocking_network_in_gui() -> list[str]:
    """Detect supported blocking calls outside explicitly dispatched local workers."""
    errors = []
    blocking_tokens = ("sleep", "requests", "urllib")
    for py_file in python_files(SRC_DIR / "gui"):
        content, tree, _ = get_file_ast(py_file)
        if tree is None or not any(token in content for token in blocking_tokens):
            continue
        aliases = _import_aliases(tree, py_file)
        parents = {
            child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)
        }
        workers = {
            arg.id
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and _qualified_name(node.func, aliases).endswith("run_in_background")
            for arg in node.args[:1]
            if isinstance(arg, ast.Name)
        }
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            name = _qualified_name(node.func, aliases)
            if not (name == "time.sleep" or name.startswith(("requests.", "urllib.request."))):
                continue
            ancestor = node
            while ancestor in parents:
                ancestor = parents[ancestor]
                if (
                    isinstance(ancestor, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and ancestor.name in workers
                ):
                    break
            else:
                errors.append(
                    f"{py_file}:{node.lineno}: Synchronous '{name}' detected in GUI code outside an explicitly dispatched worker. Use background services or main-loop timers."
                )
    return errors


def check_hardcoded_game_identities() -> list[str]:
    """Ensures game IDs/domains are dynamically resolved rather than hardcoded outside registry/config."""
    errors = []
    allowed_files = {
        (SRC_DIR / "core" / "config.py").resolve(),
        (SRC_DIR / "gui" / "controllers" / "base.py").resolve(),
        (SRC_DIR / "core" / "plugins" / "registry.py").resolve(),
    }
    pattern = re.compile(
        r'or\s+["\'](?:Cyberpunk 2077|cyberpunk2077)["\']|cand_name\s*==\s*["\']Cyberpunk 2077["\']'
    )

    for py_file in python_files(SRC_DIR):
        if py_file.resolve() in allowed_files:
            continue
        content, _, _ = get_file_ast(py_file)
        if not content:
            continue
        for lineno, line in enumerate(content.splitlines(), start=1):
            if pattern.search(line):
                errors.append(
                    f"{py_file}:{lineno}: Hardcoded game identity fallback found. "
                    f"Route game queries dynamically through plugin_registry or get_active_game_id()."
                )
    ambiguous_lowercase_slugs = {"repo", "stray"}
    identities = set()
    ambiguous_exact_titles = set()
    ambiguous_domains = set()
    for game_file in (SRC_DIR / "configs" / "plugins").glob("*/game.yaml"):
        if game_file.parent.name == "generic":
            continue
        for line in game_file.read_text(encoding="utf-8").splitlines():
            match = re.match(r'^(game_id|domain_name|display_name):\s*(["\'])(.+?)\2', line)
            if not match:
                continue
            field_name, _, raw_val = match.groups()
            folded = raw_val.casefold()
            if folded in ambiguous_lowercase_slugs:
                if field_name == "domain_name":
                    ambiguous_domains.add(folded)
                elif raw_val != folded:
                    ambiguous_exact_titles.add(raw_val)
            else:
                identities.add(folded)
    identity_pattern = (
        re.compile(
            r"(?<![a-z0-9_])(?:" + "|".join(map(re.escape, sorted(identities))) + r")(?![a-z0-9_])",
            re.IGNORECASE,
        )
        if identities
        else None
    )
    ambiguous_title_pattern = (
        re.compile(
            r"(?<![A-Za-z0-9_])(?:"
            + "|".join(map(re.escape, sorted(ambiguous_exact_titles)))
            + r")(?![A-Za-z0-9_])"
        )
        if ambiguous_exact_titles
        else None
    )
    ambiguous_url_pattern = (
        re.compile(
            r"(?:nexusmods\.com/|thunderstore\.io/c/)(?:"
            + "|".join(map(re.escape, sorted(ambiguous_domains)))
            + r")(?![a-z0-9_-])",
            re.IGNORECASE,
        )
        if ambiguous_domains
        else None
    )
    for py_file in python_files(TESTS_DIR):
        if py_file == TESTS_DIR / "test_plugins.py":
            continue
        content, tree, _ = get_file_ast(py_file)
        if tree is None:
            continue
        if not any(esc in content for esc in ("\\x", "\\u", "\\U", "\\N")):
            screen = content.replace("\\'", "'").replace('\\"', '"') if "\\" in content else content
            if not (
                (identity_pattern and identity_pattern.search(screen))
                or (ambiguous_title_pattern and ambiguous_title_pattern.search(screen))
                or (ambiguous_url_pattern and ambiguous_url_pattern.search(screen))
            ):
                continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                if (
                    (identity_pattern and identity_pattern.search(node.value))
                    or (ambiguous_title_pattern and ambiguous_title_pattern.search(node.value))
                    or (ambiguous_url_pattern and ambiguous_url_pattern.search(node.value))
                ):
                    errors.append(
                        f"{py_file}:{node.lineno}: Concrete game identity in generic tests."
                    )
    return errors


def check_swallowed_exceptions(
    baseline: set[str], strict: bool = False, max_best_effort: int = 0
) -> list[str]:
    """Reject broad unexpected swallows, permitting explicit specific recovery."""
    errors = []
    best_effort_count = 0
    log_methods = {"debug", "info", "warning", "warn", "error", "exception", "critical", "log"}
    for py_file in python_files(SRC_DIR):
        content, tree, _ = get_file_ast(py_file)
        if tree is None or "except" not in content:
            continue
        lines = content.splitlines()
        for node in ast.walk(tree):
            if not isinstance(node, ast.ExceptHandler):
                continue
            exc_type = "bare" if node.type is None else ast.unparse(node.type)
            caught = (
                {part.id for part in ast.walk(node.type) if isinstance(part, ast.Name)}
                if node.type is not None
                else set()
            )
            if node.type is None or "BaseException" in caught:
                errors.append(
                    f"{py_file}:{node.lineno}: Bare 'except:' or BaseException handler swallows process-control exceptions. Catch specific exception types."
                )
                continue
            if (
                "# best-effort"
                in "\n".join(lines[max(0, node.lineno - 2) : node.lineno + 2]).lower()
            ):
                best_effort_count += 1
                continue
            executable = list(_walk_scope(node))
            has_raise = any(isinstance(part, ast.Raise) for part in executable)
            has_log = any(
                isinstance(part, ast.Call)
                and (
                    isinstance(part.func, ast.Attribute)
                    and part.func.attr in log_methods
                    and _qualified_name(part.func.value, {}).rsplit(".", 1)[-1].lower()
                    in {"logger", "_logger", "log", "_log", "logging"}
                    or isinstance(part.func, ast.Name)
                    and part.func.id == "print"
                )
                for part in executable
            )
            if has_raise or has_log:
                continue
            has_pass = len(node.body) == 1 and isinstance(node.body[0], ast.Pass)
            if "Exception" not in caught and not has_pass:
                continue
            key = f"{get_rel(py_file)}:{node.lineno}:{'silent_pass' if has_pass else 'unlogged'}:{exc_type}"
            if strict or key not in baseline:
                errors.append(
                    f"{py_file}:{node.lineno}: Unexpected silent handler for '{exc_type}'. Preserve diagnostic context or propagate the failure; specific expected errors may use explicit recovery."
                )
    if best_effort_count > max_best_effort:
        errors.append(
            f"Architecture violation: Detected {best_effort_count} '# best-effort' exception annotations, exceeding the allowed ratchet ceiling ({max_best_effort}). Use explicit recovery or diagnostics."
        )
    return errors


def check_production_shims_for_tests(baseline: set[str], strict: bool = False) -> list[str]:
    """Ensures no test mocks or dummy compatibility classes are added to production code."""
    errors = []
    shim_re = re.compile(r"backward[s]?\s+compatibility|test\s+compatibility", re.IGNORECASE)
    fallback_re = re.compile(r"fallback.*\btests?\b|\btests?\b.*fallback", re.IGNORECASE)

    for py_file in python_files(SRC_DIR):
        rel_path = get_rel(py_file)
        content, tree, _ = get_file_ast(py_file)
        if tree is None:
            continue
        content_lower = content.lower()
        if "compatibility" in content_lower or "fallback" in content_lower:
            for i, line in enumerate(content.splitlines(), 1):
                if shim_re.search(line) or (
                    "#" in line and fallback_re.search(line.split("#", 1)[1])
                ):
                    key = f"{rel_path}:{i}"
                    if strict or key not in baseline:
                        errors.append(
                            f"{py_file}:{i}: Production code contains compatibility/test shim: "
                            f"'{line.strip()}'. Update tests to inspect public APIs instead."
                        )

        shim_ast_tokens = (
            "pytest",
            "unittest",
            "PYTEST_CURRENT_TEST",
            "_Buffer",
            "_Mock",
            "MockHelper",
            "Dummy",
        )
        if "compatibility" in content_lower or any(token in content for token in shim_ast_tokens):
            for node in ast.walk(tree):
                if isinstance(node, (ast.Import, ast.ImportFrom)):
                    modules = (
                        [a.name for a in node.names]
                        if isinstance(node, ast.Import)
                        else [node.module or ""]
                    )
                    if any(
                        m == "pytest"
                        or m.startswith("pytest.")
                        or m == "unittest"
                        or m.startswith("unittest.")
                        for m in modules
                    ):
                        errors.append(
                            f"{py_file}:{node.lineno}: Test framework import in production code."
                        )
                if isinstance(node, ast.Constant) and node.value == "PYTEST_CURRENT_TEST":
                    errors.append(
                        f"{py_file}:{node.lineno}: Test environment lookup in production code."
                    )
                if isinstance(node, (ast.ClassDef, ast.FunctionDef)):
                    if node.name in ("_Buffer", "_Mock", "MockHelper") or (
                        isinstance(node, ast.ClassDef) and node.name.startswith(("_Mock", "Dummy"))
                    ):
                        errors.append(
                            f"{py_file}:{node.lineno}: Synthetic test mock/dummy '{node.name}' "
                            f"detected in production code. Never add test mock helpers to src/."
                        )
                    doc = ast.get_docstring(node)
                    if doc and re.search(
                        r"for\s+(test|backward[s]?)\s+compatibility", doc, re.IGNORECASE
                    ):
                        key = f"{rel_path}:{node.lineno}"
                        if strict or key not in baseline:
                            errors.append(
                                f"{py_file}:{node.lineno}: '{node.name}' docstring marks it as a "
                                f"test/compatibility shim. Clean up production code and update tests."
                            )
    return errors


def check_canonical_desktop_utils(baseline: set[str], strict: bool = False) -> list[str]:
    """Ensures xdg-open subprocess calls are centralized in gui.utils.desktop."""
    errors = []
    for py_file in python_files(SRC_DIR):
        rel_path = get_rel(py_file)
        if rel_path == "src/dunamodmanager/gui/utils/desktop.py":
            continue

        content, tree, _ = get_file_ast(py_file)
        if tree is None or "xdg-open" not in content:
            continue

        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                call_str = ast.unparse(node) if hasattr(ast, "unparse") else ""
                if "xdg-open" in call_str and "Popen" in call_str:
                    key = f"{rel_path}:{node.lineno}"
                    if strict or key not in baseline:
                        errors.append(
                            f"{py_file}:{node.lineno}: Direct 'xdg-open' subprocess call detected. "
                            f"Use gui.utils.desktop.open_url() or reveal_in_file_manager() instead."
                        )
    return errors


def check_canonical_formatting_helpers(baseline: set[str], strict: bool = False) -> list[str]:
    """Ensures size/byte formatting helpers are centralized in core.utils.formatting."""
    errors = []
    target_helpers = {"_format_size", "_format_bytes", "_get_dir_size"}

    for py_file in python_files(SRC_DIR):
        rel_path = get_rel(py_file)
        if rel_path == "src/dunamodmanager/core/utils/formatting.py":
            continue

        content, tree, _ = get_file_ast(py_file)
        if tree is None or not any(h in content for h in target_helpers):
            continue

        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if node.name in target_helpers:
                    key = f"{rel_path}:{node.name}"
                    if strict or key not in baseline:
                        errors.append(
                            f"{py_file}:{node.lineno}: Local duplicate size/byte formatter '{node.name}' "
                            f"detected. Import canonical format_size from dunamodmanager.core.utils.formatting."
                        )
    return errors


def check_test_assert_hygiene(baseline: set[str], strict: bool = False) -> list[str]:
    """Inspect executable sync/async test scopes, not unused nested helpers."""
    errors = []
    for py_file in (
        *python_files(TESTS_DIR, test_modules=True),
        *python_files(ROOT / "scripts" / "tests", test_modules=True),
    ):
        content, tree, _ = get_file_ast(py_file)
        if tree is None:
            continue
        check_raises = "raises" in content
        aliases = _import_aliases(tree, py_file) if check_raises else {}
        for node in ast.walk(tree):
            if (
                check_raises
                and isinstance(node, ast.Call)
                and _qualified_name(node.func, aliases) == "pytest.raises"
                and node.args
                and isinstance(node.args[0], ast.Name)
                and node.args[0].id in {"Exception", "BaseException"}
            ):
                errors.append(
                    f"{py_file}:{node.lineno}: pytest.raises requires a specific exception type."
                )
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith(
                "test_"
            ):
                assert_count = 0
                true_count = 0
                for part in _walk_scope(node):
                    if isinstance(part, ast.Assert):
                        assert_count += 1
                        true_count += (
                            isinstance(part.test, ast.Constant) and part.test.value is True
                        )
                    elif isinstance(part, (ast.With, ast.AsyncWith)):
                        for item in part.items:
                            if isinstance(item.context_expr, ast.Call) and getattr(
                                item.context_expr.func,
                                "attr",
                                getattr(item.context_expr.func, "id", ""),
                            ) in {"raises", "warns", "deprecated_call"}:
                                assert_count += 1
                    elif (
                        isinstance(part, ast.Call)
                        and isinstance(part.func, ast.Attribute)
                        and part.func.attr.startswith("assert")
                    ):
                        assert_count += 1
                key = f"{get_rel(py_file)}:{node.name}"
                if (assert_count == 0 or assert_count == true_count) and (
                    strict or key not in baseline
                ):
                    issue = (
                        "zero assert statements, mock verification calls, or pytest.raises contexts"
                        if not assert_count
                        else "only 'assert True'"
                    )
                    errors.append(
                        f"{py_file}:{node.lineno}: Test '{node.name}' contains {issue}. Verify meaningful observable behavior."
                    )
    return errors


def check_no_cosmetic_gui_tests(baseline: set[str], strict: bool = False) -> list[str]:
    """Ensures tests do not assert static widget geometry, padding, or pixel margins."""
    errors = []
    if not TESTS_DIR.exists():
        return errors

    cosmetic_methods = {
        "get_size_request",
        "get_margin_top",
        "get_margin_bottom",
        "get_margin_start",
        "get_margin_end",
        "get_allocated_width",
        "get_allocated_height",
        "get_spacing",
    }

    for py_file in python_files(TESTS_DIR, test_modules=True):
        rel_path = get_rel(py_file)
        content, tree, _ = get_file_ast(py_file)
        if tree is None or not any(m in content for m in cosmetic_methods):
            continue

        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if node.func.attr in cosmetic_methods:
                    key = f"{rel_path}:{node.lineno}:{node.func.attr}"
                    if strict or key not in baseline:
                        errors.append(
                            f"{py_file}:{node.lineno}: Cosmetic GUI introspection "
                            f"'{node.func.attr}()' detected in tests. Tests must verify behavioral "
                            f"state transitions, signals, or model visibility."
                        )
    return errors


def check_no_mock_explosions(baseline: set[str], strict: bool = False) -> list[str]:
    """Flag known large mock comprehensions; unknown counts remain unknown."""
    errors = []
    for py_file in python_files(TESTS_DIR, test_modules=True):
        content, tree, _ = get_file_ast(py_file)
        if tree is None or "Mock" not in content or "range" not in content:
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.ListComp) or not isinstance(node.elt, ast.Call):
                continue
            if getattr(node.elt.func, "id", getattr(node.elt.func, "attr", "")) not in {
                "Mock",
                "MagicMock",
            }:
                continue
            for gen in node.generators:
                call = gen.iter
                if (
                    not isinstance(call, ast.Call)
                    or not isinstance(call.func, ast.Name)
                    or call.func.id != "range"
                ):
                    continue
                if not 1 <= len(call.args) <= 3 or not all(
                    isinstance(arg, ast.Constant) and type(arg.value) is int for arg in call.args
                ):
                    continue
                values = [
                    arg.value
                    for arg in call.args
                    if isinstance(arg, ast.Constant) and isinstance(arg.value, int)
                ]
                try:
                    count = len(range(*values))
                except ValueError, OverflowError:
                    continue
                key = f"{get_rel(py_file)}:{node.lineno}"
                if count > 100 and (strict or key not in baseline):
                    errors.append(
                        f"{py_file}:{node.lineno}: High-volume mock allocation ({count} objects). Prefer cheap synthetic fixtures while preserving distinct identities and the actual boundary when behavior depends on them."
                    )
    return errors


def check_no_arbitrary_test_sleeps(baseline: set[str], strict: bool = False) -> list[str]:
    """Reject arbitrary time.sleep() calls in tests."""
    errors = []
    allowed_file = TESTS_DIR / "docker" / "test_dev_io_linter.py"

    for py_file in (*python_files(TESTS_DIR), *python_files(ROOT / "scripts" / "tests")):
        if py_file == allowed_file:
            continue
        rel_path = get_rel(py_file)
        content, tree, _ = get_file_ast(py_file)
        if tree is None or "sleep" not in content:
            continue
        aliases = _import_aliases(tree, py_file)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                if _qualified_name(node.func, aliases) in {"time.sleep", "asyncio.sleep"}:
                    key = f"{rel_path}:{node.lineno}"
                    if strict or key not in baseline:
                        errors.append(
                            f"{py_file}:{node.lineno}: Arbitrary 'time.sleep()' detected in test. "
                            "Use "
                            "deterministic polling, mocks, or GLib loops."
                        )
    return errors


def check_gui_imports_in_core() -> list[str]:
    """Resolve supported absolute and package-relative core-to-GUI imports."""
    errors = []
    for py_file in python_files(SRC_DIR / "core"):
        content, tree, _ = get_file_ast(py_file)
        if tree is None or "gui" not in content:
            continue
        package = [SRC_DIR.name, *py_file.relative_to(SRC_DIR).parts[:-1]]
        for node in ast.walk(tree):
            names = []
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                if node.level:
                    prefix = package[: len(package) - node.level + 1]
                    module = ".".join([*prefix, *(node.module or "").split(".")]).strip(".")
                else:
                    module = node.module or ""
                names = [module, *(f"{module}.{alias.name}" for alias in node.names)]
            if any(
                name == f"{SRC_DIR.name}.gui" or name.startswith(f"{SRC_DIR.name}.gui.")
                for name in names
            ):
                errors.append(
                    f"{py_file}:{getattr(node, 'lineno', 1)}: Core module imports GUI module. core/ must remain fully headless and never depend on gui/."
                )
    return errors


def check_sys_modules_lookups(baseline: set[str], strict: bool = False) -> list[str]:
    """Check sys.modules imports/aliases, not arbitrary .modules attributes."""
    errors = []
    for py_file in python_files(SRC_DIR):
        content, tree, _ = get_file_ast(py_file)
        if tree is None or "modules" not in content:
            continue
        aliases = _import_aliases(tree, py_file)
        for node in ast.walk(tree):
            value = (
                node.value
                if isinstance(node, ast.Subscript)
                else node.func.value
                if isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "get"
                else None
            )
            if value is not None and _qualified_name(value, aliases) == "sys.modules":
                lineno = getattr(node, "lineno", 1)
                key = f"{get_rel(py_file)}:{lineno}"
                if strict or key not in baseline:
                    errors.append(
                        f"{py_file}:{lineno}: Dynamic 'sys.modules' lookup detected. Import or inject dependencies instead."
                    )
    return errors


def check_glib_event_loop_safety(baseline: set[str], strict: bool = False) -> list[str]:
    """Check returned expressions of supported GLib callback forms."""
    errors = []
    for py_file in python_files(SRC_DIR / "gui"):
        content, tree, _ = get_file_ast(py_file)
        if tree is None or ("idle_add" not in content and "timeout_add" not in content):
            continue
        aliases = _import_aliases(tree, py_file)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            name = _qualified_name(node.func, aliases)
            call_name = name.rsplit(".", 1)[-1]
            if call_name not in {"idle_add", "timeout_add", "timeout_add_seconds"}:
                continue
            if not (
                name.startswith(("GLib.", "gi.repository.GLib."))
                or isinstance(node.func, ast.Name)
                and node.func.id in aliases
            ):
                continue
            index = 0 if call_name == "idle_add" else 1
            callback = (
                node.args[index]
                if len(node.args) > index
                else next(
                    (kw.value for kw in node.keywords if kw.arg in {"function", "callback"}), None
                )
            )
            value = callback.body if isinstance(callback, ast.Lambda) else callback
            branches = [value.body, value.orelse] if isinstance(value, ast.IfExp) else [value]
            dangerous = any(
                isinstance(part, ast.Attribute)
                and part.attr in {"grab_focus", "activate"}
                or isinstance(part, ast.Call)
                and isinstance(part.func, ast.Attribute)
                and part.func.attr in {"grab_focus", "activate"}
                for part in branches
            )
            key = f"{get_rel(py_file)}:{node.lineno}"
            if dangerous and (strict or key not in baseline):
                errors.append(
                    f"{py_file}:{node.lineno}: Boolean-returning GTK callback passed to {call_name}(). One-shot callbacks must explicitly return False / GLib.SOURCE_REMOVE."
                )
    return errors


def main() -> int:
    parser = argparse.ArgumentParser(description="Supported static architecture and safety checks")
    parser.add_argument("--strict", action="store_true", help="Ignore configured debt exemptions")
    parser.add_argument(
        "--audit-debt",
        action="store_true",
        help="Report unexempted diagnostic counts and configured debt; inventory mode, not a validation pass",
    )
    args = parser.parse_args()
    strict = args.strict or args.audit_debt
    try:
        baseline = load_baseline()
    except (OSError, ValueError) as error:
        print(f"Invalid debt baseline {BASELINE_FILE}: {error}", file=sys.stderr)
        return 2

    token = _SCAN.set(ScanSnapshot())
    try:
        return run_checks(baseline, strict=strict, audit_debt=args.audit_debt)
    finally:
        _SCAN.reset(token)


def run_checks(baseline: dict[str, Any], *, strict: bool, audit_debt: bool) -> int:
    files: set[Path] = set()
    discovery_errors = []
    for root in (SRC_DIR, TESTS_DIR):
        if not root.is_dir():
            discovery_errors.append(f"Missing scan directory: {root}")
            continue
        discovered = set(python_files(root))
        if not discovered:
            discovery_errors.append(f"No Python files found in scan directory: {root}")
        files.update(discovered)
    for py_file in sorted(files):
        _, tree, error = get_file_ast(py_file)
        if error is not None or tree is None:
            discovery_errors.append(f"{py_file}: Cannot analyze Python source: {error}")
    if discovery_errors:
        print("\n".join(discovery_errors), file=sys.stderr)
        return 2

    checks = [
        ("GTK4 Pango Markup Safety", check_gtk_markup_safety),
        ("Headless Separation (Core -> GUI Imports)", check_gui_imports_in_core),
        ("GUI Non-Blocking Thread Safety", check_no_blocking_network_in_gui),
        ("Dynamic Game Plugin Resolution", check_hardcoded_game_identities),
        (
            "Exception Safety & Logging Hygiene",
            lambda: check_swallowed_exceptions(
                baseline.get("swallowed_exceptions", set()),
                strict,
                max_best_effort=int(baseline.get("max_best_effort_tags", 0)),
            ),
        ),
        (
            "Zero Production Shims Policy",
            lambda: check_production_shims_for_tests(
                baseline.get("production_shims", set()), strict
            ),
        ),
        (
            "Canonical Desktop Utilities",
            lambda: check_canonical_desktop_utils(baseline.get("xdg_open_calls", set()), strict),
        ),
        (
            "Canonical Formatting Helpers",
            lambda: check_canonical_formatting_helpers(
                baseline.get("duplicate_helpers", set()), strict
            ),
        ),
        (
            "Test Assertion Hygiene",
            lambda: check_test_assert_hygiene(baseline.get("zero_assert_tests", set()), strict),
        ),
        (
            "No Cosmetic GUI Introspection in Tests",
            lambda: check_no_cosmetic_gui_tests(baseline.get("cosmetic_gui_tests", set()), strict),
        ),
        (
            "No High-Volume Mock Explosions in Tests",
            lambda: check_no_mock_explosions(baseline.get("mock_explosions", set()), strict),
        ),
        (
            "No Arbitrary Sleeps in Tests",
            lambda: check_no_arbitrary_test_sleeps(baseline.get("test_sleeps", set()), strict),
        ),
        (
            "Static Dependency Resolution (No sys.modules)",
            lambda: check_sys_modules_lookups(baseline.get("sys_modules_lookups", set()), strict),
        ),
        (
            "GLib Event Loop Dispatch Safety",
            lambda: check_glib_event_loop_safety(baseline.get("glib_idle_hazards", set()), strict),
        ),
    ]

    all_errors: list[str] = []
    print("=== Duna Mod Manager Architectural & Safety Linter ===")

    for name, check_fn in checks:
        errs = check_fn()
        if audit_debt:
            print(f"Debt inventory: {name}: {len(errs)} diagnostic(s) without exemptions")
        if errs:
            print(f"✗ {name}: {len(errs)} issue(s) detected")
            all_errors.extend(errs)
        else:
            print(f"✓ {name}: Passed")

    if audit_debt:
        configured = {
            key: sorted(value) if isinstance(value, set) else value
            for key, value in baseline.items()
        }
        print("Configured debt: " + json.dumps(configured, sort_keys=True))
        for error in all_errors:
            print(f"  • {error}")
        print(f"Inventory only: {len(all_errors)} diagnostic(s); this is not a validation pass.")
        return 0

    if all_errors:
        print("\n[Failures Detected]:")
        for err in all_errors:
            print(f"  • {err}")
        print("\n✗ Architectural linter failed. Please address the violations above.")
        return 1

    print(f"\n✓ Supported static guardrail checks passed ({len(files)} Python files analyzed).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
