"""Detect untranslated user-facing strings in Python source."""

from __future__ import annotations

import ast
import os
import re
import stat
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from scripts.plugin_messages import hook_literals

from . import catalog as catalogs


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
    rel = str(
        py_file.relative_to(catalogs.ROOT) if py_file.is_relative_to(catalogs.ROOT) else py_file
    )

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
