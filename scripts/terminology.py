"""Validate DMM terminology, render the English glossary and flag wording for review."""

from __future__ import annotations

import argparse
import re
import sys
import textwrap
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[1]
TEXT = {"term", "definition", "example", "guidance", "guide"}
LISTS = {"related", "avoid", "implementation"}


class RegistryLoader(yaml.SafeLoader):
    """Reject duplicate IDs and fields instead of silently replacing a definition."""

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[Any, Any]:
        mapping = super().construct_mapping(node, deep=deep)
        if len(mapping) != len(node.value):
            raise ValueError(f"Duplicate key near line {node.start_mark.line + 1}")
        return mapping


def _text(value: object) -> bool:
    return isinstance(value, str) and bool(value) and value == value.strip() and "\n" not in value


def load_registry(docs: Path) -> dict[str, dict[str, Any]]:
    data = yaml.load((docs / "terminology.yaml").read_text(encoding="utf-8"), Loader=RegistryLoader)
    if not isinstance(data, dict) or not data:
        raise ValueError("Expected a nonempty mapping of concept IDs")
    names: dict[str, str] = {}
    for key, entry in data.items():
        if not isinstance(key, str) or not re.fullmatch(r"[a-z][a-z0-9_]*", key):
            raise ValueError(f"Invalid concept ID {key!r}")
        if not isinstance(entry, dict) or set(entry) != TEXT | LISTS:
            raise ValueError(f"{key} requires exactly {sorted(TEXT | LISTS)}")
        for field in TEXT:
            if not _text(entry[field]):
                raise ValueError(f"{key}.{field} must be nonempty single-line text")
        for field in LISTS:
            items = entry[field]
            if (
                not isinstance(items, list)
                or not all(map(_text, items))
                or len(set(items)) != len(items)
            ):
                raise ValueError(f"{key}.{field} must be a list of distinct strings")
        if not entry["implementation"]:
            raise ValueError(f"{key} needs an implementation reference")
        for related in entry["related"]:
            if related == key or related not in data:
                raise ValueError(f"{key} has invalid related concept {related}")
        guide = entry["guide"]
        if (
            not re.fullmatch(r"[A-Za-z0-9-]+\.md", guide)
            or guide == "Glossary.md"
            or not (docs / "wiki" / guide).is_file()
        ):
            raise ValueError(f"{key} has invalid guide {guide}")
        for name in [entry["term"], *entry["avoid"]]:
            normalized = " ".join(name.casefold().split())
            if normalized in names:
                raise ValueError(f"{name!r} conflicts with {names[normalized]} in {key}")
            names[normalized] = key
    return data


def render_glossary(registry: dict[str, dict[str, Any]]) -> str:
    blocks = ["# Glossary", "Use these examples to tell similar actions and tools apart."]
    for entry in sorted(registry.values(), key=lambda item: item["term"].casefold()):
        guide = entry["guide"]
        blocks.extend(
            [
                f"## {entry['term']}",
                textwrap.fill(entry["definition"], width=100),
                textwrap.fill(entry["example"], width=100),
                f"[{entry['term']} guide]({guide})",
            ]
        )
    return "\n\n".join(blocks) + "\n"


def audit(root: Path, registry: dict[str, dict[str, Any]]) -> Iterator[str]:
    """Report matches for human review, including internal uses that may be intentional."""
    aliases = {
        " ".join(alias.casefold().split()): entry["term"]
        for entry in registry.values()
        for alias in entry["avoid"]
    }
    if not aliases:
        return
    phrases = (r"\s+".join(map(re.escape, alias.split())) for alias in aliases)
    pattern = re.compile(r"\b(?:" + "|".join(phrases) + r")\b")
    src = root / "src" / "dunamodmanager"
    paths = [
        *src.rglob("*.py"),
        *src.glob("translations/**/en-US.json"),
        *src.glob("configs/plugins/**/*.yaml"),
        *root.glob("docs/wiki/*.md"),
    ]
    for path in sorted(paths):
        text = path.read_text(encoding="utf-8").casefold()
        for match in pattern.finditer(text):
            phrase = " ".join(match.group().split())
            number = text.count("\n", 0, match.start()) + 1
            yield f"{path.relative_to(root)}:{number}: {phrase!r} -> {aliases[phrase]}"


def main(argv: list[str] | None = None, *, root: Path = ROOT) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write", action="store_true", help="Regenerate docs/wiki/Glossary.md")
    parser.add_argument("--audit", action="store_true", help="List discouraged phrases for review")
    args = parser.parse_args(argv)
    docs = root / "docs"
    path = docs / "wiki" / "Glossary.md"
    try:
        registry = load_registry(docs)
        rendered = render_glossary(registry)
        if args.audit:
            for line in audit(root, registry):
                print(line)
        if args.write:
            path.write_text(rendered, encoding="utf-8")
        elif not path.is_file() or path.read_text(encoding="utf-8") != rendered:
            print("Glossary is stale. Run python scripts/terminology.py --write", file=sys.stderr)
            return 1
    except (ValueError, OSError, yaml.YAMLError) as exc:
        print(f"Terminology error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
