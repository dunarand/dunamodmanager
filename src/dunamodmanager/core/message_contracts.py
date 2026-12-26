"""Dependency-free message contracts shared by runtime and catalog tooling."""

import re
import string
import xml.etree.ElementTree as ET
from typing import Any

PLURAL_CATEGORIES = {"zero", "one", "two", "few", "many", "other"}


def locale_entry_problem(value: Any, master_value: Any) -> str | None:
    if isinstance(master_value, dict) and not isinstance(value, dict):
        return "expects a plural object matching the master catalog"
    if isinstance(master_value, str) and not isinstance(value, str):
        return "expects a string matching the master catalog"
    if isinstance(value, dict):
        if "other" not in value:
            return "plural object is missing the 'other' variant"
        if set(value) - PLURAL_CATEGORIES or not all(
            isinstance(v, str) and v.strip() for v in value.values()
        ):
            return "invalid plural categories or values"
    elif isinstance(value, str) and not value.strip():
        return "empty message"
    return None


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


def placeholders_match(original: str, translated: str, plural: bool) -> bool:
    """Plural callers always supply count, even for a literal English singular."""

    def signature(text: str) -> set[tuple[str, str | None, str | None]]:
        format_fields(text)
        return {
            (name, spec, conversion)
            for _, name, spec, conversion in string.Formatter().parse(text)
            if name is not None
        }

    expected = signature(original)
    actual = signature(translated)
    if plural and ("count", "", None) not in expected:
        actual.discard(("count", "", None))
    return actual == expected


def markup_error(template: str, *, required: bool = True) -> str | None:
    """Validate XML structure and supported Pango/label elements without GI."""
    if not required and not re.search(r"</?[A-Za-z]|<!|<\?", template):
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


def markup_signature(template: str) -> list[tuple[str, list[tuple[str, str]]]]:
    if not re.search(r"</?[A-Za-z]", template) or markup_error(template):
        return []
    root = ET.fromstring(f"<markup>{template}</markup>")
    return sorted(
        (element.tag, sorted(element.attrib.items()))
        for element in root.iter()
        if element is not root
    )


def translation_contract_error(english_value: Any, locale_value: Any) -> str | None:
    """Validate a single locale message against its English contract."""
    if problem := locale_entry_problem(locale_value, english_value):
        return problem
    variants = locale_value.items() if isinstance(locale_value, dict) else [("other", locale_value)]
    for category, tmpl in variants:
        if not isinstance(tmpl, str):
            continue
        original = (
            english_value.get(category, english_value.get("other"))
            if isinstance(english_value, dict)
            else english_value
        )
        try:
            format_fields(tmpl)
            if isinstance(original, str) and not placeholders_match(
                original, tmpl, isinstance(english_value, dict)
            ):
                return f"placeholder mismatch in '{category}' relative to English"
        except ValueError as exc:
            return f"invalid format template: {exc}"
        if "<code>" in tmpl or "</code>" in tmpl:
            return "contains deprecated <code> tag; use <tt> for Pango monospace"
        invalid_markup = markup_error(
            tmpl, required=isinstance(original, str) and bool(markup_signature(original))
        )
        if invalid_markup:
            return f"invalid markup: {invalid_markup}"
        if isinstance(original, str) and markup_signature(original) != markup_signature(tmpl):
            return f"markup mismatch in '{category}' relative to English"
    return None
