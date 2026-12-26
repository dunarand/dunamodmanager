"""Validate DMM terminology, render English and localized glossaries, and flag wording for review."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
import textwrap
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[1]
TEXT = {"term", "definition", "example", "guidance", "guide"}
LISTS = {"related", "avoid", "implementation"}

DEFAULT_LOCALE = "en-US"
COMPANION_DIR_NAME = "terminology"
GLOSSARY_META_KEY = "_glossary"
GLOSSARY_META_FIELDS = {"title", "intro", "guide_link"}
COMPANION_TEXT = {"term", "definition", "example", "guidance"}
COMPANION_FIELDS = COMPANION_TEXT | {"avoid", "source_digest"}
SOURCE_DIGEST_FIELDS = ("term", "definition", "example", "guidance")

_CONCEPT_ID_RE = re.compile(r"[a-z][a-z0-9_]*")
_LOCALE_CODE_RE = re.compile(r"^[A-Za-z]{2,3}(?:[-_][A-Za-z0-9]{2,8})*$")
_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")


class RegistryLoader(yaml.SafeLoader):
    """Reject duplicate IDs, duplicate fields, and unhashable mapping keys."""

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[Any, Any]:
        if not isinstance(node, yaml.MappingNode):
            return super().construct_mapping(node, deep=deep)
        self.flatten_mapping(node)
        mapping: dict[Any, Any] = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            try:
                hash(key)
            except TypeError as exc:
                raise ValueError(
                    f"Unhashable key near line {key_node.start_mark.line + 1}"
                ) from exc
            if key in mapping:
                raise ValueError(f"Duplicate key near line {key_node.start_mark.line + 1}")
            mapping[key] = self.construct_object(value_node, deep=deep)
        return mapping


@dataclass(frozen=True)
class GlossaryMetadata:
    """Optional localized chrome for a generated glossary page."""

    title: str = "Glossary"
    intro: str = "Use these examples to tell similar actions and tools apart."
    guide_link: str = "{term} guide"


@dataclass(frozen=True)
class LocaleTermEntry:
    """Locale-specific preferred term and optional usage guidance for one concept ID."""

    concept_id: str
    term: str
    definition: str | None = None
    example: str | None = None
    guidance: str | None = None
    avoid: tuple[str, ...] = ()
    source_digest: str | None = None


@dataclass(frozen=True)
class LocaleTerminology:
    """Validated companion terminology file for one non-English locale."""

    locale: str
    path: Path
    terms: dict[str, LocaleTermEntry]
    glossary: GlossaryMetadata = GlossaryMetadata()


@dataclass(frozen=True)
class ResolvedLocaleTerm:
    """Resolved concept for a locale with English fallback and stale-guidance status."""

    concept_id: str
    english_term: str
    preferred_term: str
    definition: str
    example: str
    english_guidance: str
    guidance: str
    locale_guidance: str | None
    guide: str
    avoid: tuple[str, ...]
    source_digest: str
    reviewed_digest: str | None
    fallback: bool
    stale: bool
    stale_reason: str | None
    status: str  # "current" | "stale" | "fallback"


def _text(value: object) -> bool:
    return isinstance(value, str) and bool(value) and value == value.strip() and "\n" not in value


def validate_locale_code(locale: str) -> str:
    """Validate that a locale identifier is a safe single path segment."""
    if not isinstance(locale, str) or not _LOCALE_CODE_RE.fullmatch(locale):
        raise ValueError(f"Invalid locale code {locale!r}")
    return locale


def concept_source_digest(entry: Mapping[str, Any]) -> str:
    """Return deterministic SHA-256 digest of a concept's translatable English source fields."""
    payload = {field: entry[field] for field in SOURCE_DIGEST_FIELDS}
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return f"sha256:{hashlib.sha256(canonical.encode('utf-8')).hexdigest()}"


def _ensure_contained(base: Path, target: Path, label: str) -> Path:
    """Verify that target resolves inside base without symlink traversal."""
    resolved_base = base.resolve()
    try:
        resolved_target = target.resolve()
    except OSError as exc:
        raise ValueError(f"{label} cannot be resolved: {exc}") from exc
    if not resolved_target.is_relative_to(resolved_base):
        raise ValueError(f"{label} escapes {resolved_base}")
    return resolved_target


def _write_text_atomic(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        mode = path.stat().st_mode & 0o777
    except FileNotFoundError:
        mode = 0o644
    tmp_name: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", dir=path.parent, delete=False
        ) as tmp:
            tmp_name = tmp.name
            tmp.write(content)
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


def load_registry(docs: Path) -> dict[str, dict[str, Any]]:
    data = yaml.load((docs / "terminology.yaml").read_text(encoding="utf-8"), Loader=RegistryLoader)
    if not isinstance(data, dict) or not data:
        raise ValueError("Expected a nonempty mapping of concept IDs")
    names: dict[str, str] = {}
    for key, entry in data.items():
        if not isinstance(key, str) or not _CONCEPT_ID_RE.fullmatch(key):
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


def discover_companion_locales(docs: Path) -> list[str]:
    """Discover and validate all companion locale YAML files under docs/terminology/."""
    companion_dir = docs / COMPANION_DIR_NAME
    if not companion_dir.exists() and not companion_dir.is_symlink():
        return []
    resolved_dir = _ensure_contained(docs, companion_dir, f"docs/{COMPANION_DIR_NAME}")
    if not resolved_dir.is_dir():
        raise ValueError(f"docs/{COMPANION_DIR_NAME} must be a directory")

    locales: list[str] = []
    for entry in sorted(resolved_dir.iterdir()):
        if entry.name.startswith("."):
            continue
        if entry.is_dir() and not entry.is_symlink():
            raise ValueError(f"Unexpected directory in docs/{COMPANION_DIR_NAME}: {entry.name}")
        if entry.suffix != ".yaml":
            raise ValueError(f"Unexpected non-YAML file in docs/{COMPANION_DIR_NAME}: {entry.name}")
        resolved_entry = _ensure_contained(
            resolved_dir, entry, f"docs/{COMPANION_DIR_NAME}/{entry.name}"
        )
        if resolved_entry != resolved_dir / entry.name or not resolved_entry.is_file():
            raise ValueError(f"Companion file escapes docs/{COMPANION_DIR_NAME}: {entry.name}")
        locale = validate_locale_code(entry.stem)
        if locale == DEFAULT_LOCALE:
            raise ValueError(
                f"English source terminology belongs in docs/terminology.yaml, not {entry.name}"
            )
        locales.append(locale)
    return locales


def _parse_glossary_metadata(locale: str, raw_meta: Any) -> GlossaryMetadata:
    if raw_meta is None:
        return GlossaryMetadata()
    if not isinstance(raw_meta, dict):
        raise ValueError(f"{locale}.{GLOSSARY_META_KEY} must be a mapping")
    extra = set(raw_meta) - GLOSSARY_META_FIELDS
    if extra:
        raise ValueError(f"{locale}.{GLOSSARY_META_KEY} has unknown field(s): {sorted(extra)}")
    defaults = GlossaryMetadata()
    values: dict[str, str] = {
        "title": defaults.title,
        "intro": defaults.intro,
        "guide_link": defaults.guide_link,
    }
    for field in GLOSSARY_META_FIELDS:
        if field in raw_meta:
            val = raw_meta[field]
            if not _text(val):
                raise ValueError(
                    f"{locale}.{GLOSSARY_META_KEY}.{field} must be nonempty single-line text"
                )
            values[field] = val
    if "{term}" not in values["guide_link"]:
        raise ValueError(
            f"{locale}.{GLOSSARY_META_KEY}.guide_link must include '{{term}}' placeholder"
        )
    try:
        values["guide_link"].format(term="Term")
    except (KeyError, ValueError, IndexError) as exc:
        raise ValueError(
            f"{locale}.{GLOSSARY_META_KEY}.guide_link has invalid format template: {exc}"
        ) from exc
    return GlossaryMetadata(
        title=values["title"],
        intro=values["intro"],
        guide_link=values["guide_link"],
    )


def load_locale_companion(
    docs: Path,
    locale: str,
    registry: Mapping[str, Mapping[str, Any]],
) -> LocaleTerminology | None:
    """Load and validate an optional locale companion file keyed by canonical concept ID."""
    safe_locale = validate_locale_code(locale)
    if safe_locale == DEFAULT_LOCALE:
        return None
    companion_dir = docs / COMPANION_DIR_NAME
    if not companion_dir.exists() and not companion_dir.is_symlink():
        return None
    resolved_dir = _ensure_contained(docs, companion_dir, f"docs/{COMPANION_DIR_NAME}")
    if not resolved_dir.is_dir():
        raise ValueError(f"docs/{COMPANION_DIR_NAME} must be a directory")

    candidate = resolved_dir / f"{safe_locale}.yaml"
    if not candidate.exists() and not candidate.is_symlink():
        return None
    resolved_file = _ensure_contained(
        resolved_dir, candidate, f"docs/{COMPANION_DIR_NAME}/{safe_locale}.yaml"
    )
    if resolved_file != resolved_dir / f"{safe_locale}.yaml" or not resolved_file.is_file():
        raise ValueError(f"Companion file escapes docs/{COMPANION_DIR_NAME}: {safe_locale}.yaml")

    data = yaml.load(resolved_file.read_text(encoding="utf-8"), Loader=RegistryLoader)
    if not isinstance(data, dict) or not data:
        raise ValueError(f"{safe_locale}.yaml must be a nonempty mapping of concept IDs")

    glossary_meta = _parse_glossary_metadata(safe_locale, data.get(GLOSSARY_META_KEY))
    terms: dict[str, LocaleTermEntry] = {}
    names: dict[str, str] = {}

    for key, entry in data.items():
        if key == GLOSSARY_META_KEY:
            continue
        if not isinstance(key, str) or not _CONCEPT_ID_RE.fullmatch(key):
            raise ValueError(f"{safe_locale}: invalid concept ID {key!r}")
        if key not in registry:
            raise ValueError(f"{safe_locale}: unknown concept ID {key!r}")
        if not isinstance(entry, dict):
            raise ValueError(f"{safe_locale}.{key} must be a mapping")
        extra = set(entry) - COMPANION_FIELDS
        if extra:
            raise ValueError(f"{safe_locale}.{key} has unknown field(s): {sorted(extra)}")
        if "term" not in entry or not _text(entry["term"]):
            raise ValueError(f"{safe_locale}.{key}.term must be nonempty single-line text")

        for field in ("definition", "example", "guidance"):
            if field in entry and not _text(entry[field]):
                raise ValueError(f"{safe_locale}.{key}.{field} must be nonempty single-line text")

        avoid_items: tuple[str, ...] = ()
        if "avoid" in entry:
            raw_avoid = entry["avoid"]
            if (
                not isinstance(raw_avoid, list)
                or not all(map(_text, raw_avoid))
                or len(set(raw_avoid)) != len(raw_avoid)
            ):
                raise ValueError(f"{safe_locale}.{key}.avoid must be a list of distinct strings")
            avoid_items = tuple(raw_avoid)

        source_digest: str | None = None
        if "source_digest" in entry:
            raw_digest = entry["source_digest"]
            if not isinstance(raw_digest, str) or not _DIGEST_RE.fullmatch(raw_digest):
                raise ValueError(
                    f"{safe_locale}.{key}.source_digest must be a sha256:<64-hex> digest"
                )
            source_digest = raw_digest

        for name in [entry["term"], *avoid_items]:
            normalized = " ".join(name.casefold().split())
            if normalized in names:
                raise ValueError(
                    f"{safe_locale}: {name!r} conflicts with {names[normalized]} in {key}"
                )
            names[normalized] = key

        terms[key] = LocaleTermEntry(
            concept_id=key,
            term=entry["term"],
            definition=entry.get("definition"),
            example=entry.get("example"),
            guidance=entry.get("guidance"),
            avoid=avoid_items,
            source_digest=source_digest,
        )

    if not terms:
        raise ValueError(f"{safe_locale}.yaml must define at least one concept entry")

    return LocaleTerminology(
        locale=safe_locale,
        path=resolved_file,
        terms=terms,
        glossary=glossary_meta,
    )


def load_all_locale_companions(
    docs: Path,
    registry: Mapping[str, Mapping[str, Any]],
) -> dict[str, LocaleTerminology]:
    """Load and validate every companion file under docs/terminology/."""
    companions: dict[str, LocaleTerminology] = {}
    for locale in discover_companion_locales(docs):
        companion = load_locale_companion(docs, locale, registry)
        if companion is not None:
            companions[locale] = companion
    return companions


def resolve_locale_term(
    concept_id: str,
    en_entry: Mapping[str, Any],
    companion: LocaleTerminology | None,
) -> ResolvedLocaleTerm:
    """Resolve one canonical concept for a locale with English fallback and staleness status."""
    current_digest = concept_source_digest(en_entry)
    loc_entry = companion.terms.get(concept_id) if companion is not None else None
    if loc_entry is None:
        return ResolvedLocaleTerm(
            concept_id=concept_id,
            english_term=str(en_entry["term"]),
            preferred_term=str(en_entry["term"]),
            definition=str(en_entry["definition"]),
            example=str(en_entry["example"]),
            english_guidance=str(en_entry["guidance"]),
            guidance=str(en_entry["guidance"]),
            locale_guidance=None,
            guide=str(en_entry["guide"]),
            avoid=tuple(str(item) for item in en_entry.get("avoid", ())),
            source_digest=current_digest,
            reviewed_digest=None,
            fallback=True,
            stale=False,
            stale_reason=None,
            status="fallback",
        )

    if loc_entry.source_digest is None:
        stale = True
        stale_reason: str | None = "missing_source_digest"
    elif loc_entry.source_digest != current_digest:
        stale = True
        stale_reason = "source_changed"
    else:
        stale = False
        stale_reason = None

    return ResolvedLocaleTerm(
        concept_id=concept_id,
        english_term=str(en_entry["term"]),
        preferred_term=loc_entry.term,
        definition=loc_entry.definition
        if loc_entry.definition is not None
        else str(en_entry["definition"]),
        example=loc_entry.example if loc_entry.example is not None else str(en_entry["example"]),
        english_guidance=str(en_entry["guidance"]),
        guidance=loc_entry.guidance
        if loc_entry.guidance is not None
        else str(en_entry["guidance"]),
        locale_guidance=loc_entry.guidance,
        guide=str(en_entry["guide"]),
        avoid=loc_entry.avoid,
        source_digest=current_digest,
        reviewed_digest=loc_entry.source_digest,
        fallback=False,
        stale=stale,
        stale_reason=stale_reason,
        status="stale" if stale else "current",
    )


def resolve_locale_terms(
    registry: Mapping[str, Mapping[str, Any]],
    companion: LocaleTerminology | None,
) -> dict[str, ResolvedLocaleTerm]:
    """Resolve all canonical concepts for a locale with English fallback."""
    return {
        concept_id: resolve_locale_term(concept_id, registry[concept_id], companion)
        for concept_id in sorted(registry)
    }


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


def render_localized_glossary(
    registry: Mapping[str, Mapping[str, Any]],
    companion: LocaleTerminology,
) -> str:
    """Deterministically render a localized glossary Markdown page with English fallback."""
    resolved = resolve_locale_terms(registry, companion)
    meta = companion.glossary
    blocks = [f"# {meta.title}", textwrap.fill(meta.intro, width=100)]
    for item in sorted(
        resolved.values(),
        key=lambda entry: (entry.preferred_term.casefold(), entry.concept_id),
    ):
        link_label = meta.guide_link.format(term=item.preferred_term)
        blocks.extend(
            [
                f"## {item.preferred_term}",
                textwrap.fill(item.definition, width=100),
                textwrap.fill(item.example, width=100),
                f"[{link_label}]({item.guide})",
            ]
        )
    return "\n\n".join(blocks) + "\n"


def localized_glossary_path(docs: Path, locale: str) -> Path:
    """Return validated output path docs/wiki/locales/<locale>/Glossary.md."""
    safe_locale = validate_locale_code(locale)
    wiki_root = (docs / "wiki").resolve()
    locales_root = wiki_root / "locales"
    if locales_root.is_symlink():
        _ensure_contained(wiki_root, locales_root, "docs/wiki/locales")
    locale_dir = locales_root / safe_locale
    if locale_dir.exists() or locale_dir.is_symlink():
        resolved_locale_dir = _ensure_contained(
            locales_root, locale_dir, f"docs/wiki/locales/{safe_locale}"
        )
        if (
            resolved_locale_dir != locales_root.resolve() / safe_locale
            or not resolved_locale_dir.is_dir()
        ):
            raise ValueError(f"Locale glossary directory escapes docs/wiki/locales/: {safe_locale}")
    target = locale_dir / "Glossary.md"
    if target.exists() or target.is_symlink():
        resolved_target = _ensure_contained(
            locale_dir, target, f"docs/wiki/locales/{safe_locale}/Glossary.md"
        )
        if resolved_target != locale_dir.resolve() / "Glossary.md" or not resolved_target.is_file():
            raise ValueError(
                f"Localized glossary escapes locale directory: {safe_locale}/Glossary.md"
            )
    return target


def sync_glossaries(
    docs: Path,
    *,
    write: bool = False,
    locale: str | None = None,
) -> tuple[list[Path], list[str]]:
    """Validate registries and check or write English and localized glossaries.

    Returns (stale_glossary_paths, stale_guidance_messages).
    """
    registry = load_registry(docs)
    if locale is not None:
        safe_locale = validate_locale_code(locale)
        companion = load_locale_companion(docs, safe_locale, registry)
        companions = {safe_locale: companion} if companion is not None else {}
    else:
        safe_locale = None
        companions = load_all_locale_companions(docs, registry)

    targets: list[tuple[Path, str]] = []
    if locale is None:
        targets.append((docs / "wiki" / "Glossary.md", render_glossary(registry)))

    stale_guidance: list[str] = []
    for loc, companion in sorted(companions.items()):
        resolved = resolve_locale_terms(registry, companion)
        for item in resolved.values():
            if item.stale:
                stale_guidance.append(
                    f"{loc}:{item.concept_id}: stale terminology guidance ({item.stale_reason})"
                )
        out_path = localized_glossary_path(docs, loc)
        targets.append((out_path, render_localized_glossary(registry, companion)))

    orphans: list[Path] = []
    if safe_locale is not None:
        if safe_locale not in companions:
            candidate = localized_glossary_path(docs, safe_locale)
            if candidate.is_file():
                orphans.append(candidate)
    else:
        locales_root = docs / "wiki" / "locales"
        if locales_root.is_dir():
            resolved_locales = _ensure_contained(docs / "wiki", locales_root, "docs/wiki/locales")
            for entry in sorted(resolved_locales.iterdir()):
                if entry.name.startswith(".") or not entry.is_dir():
                    continue
                if not _LOCALE_CODE_RE.fullmatch(entry.name) or entry.name in companions:
                    continue
                candidate = localized_glossary_path(docs, entry.name)
                if candidate.is_file():
                    orphans.append(candidate)

    stale_files: list[Path] = []
    for path, rendered in targets:
        current = path.read_text(encoding="utf-8") if path.is_file() else None
        if current != rendered:
            if write:
                _write_text_atomic(path, rendered)
            else:
                stale_files.append(path)

    for orphan in orphans:
        if write:
            orphan.unlink()
        else:
            stale_files.append(orphan)

    return stale_files, stale_guidance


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
        *src.glob("configs/plugins/**/translations/en-US.json"),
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
    parser.add_argument(
        "--write",
        action="store_true",
        help="Regenerate docs/wiki/Glossary.md and available localized glossaries",
    )
    parser.add_argument("--audit", action="store_true", help="List discouraged phrases for review")
    parser.add_argument(
        "--locale",
        help="Validate or regenerate only a single locale companion glossary",
    )
    args = parser.parse_args(argv)
    docs = root / "docs"
    try:
        registry = load_registry(docs)
        if args.audit:
            for line in audit(root, registry):
                print(line)
        stale_files, stale_guidance = sync_glossaries(docs, write=args.write, locale=args.locale)
        for note in stale_guidance:
            print(note, file=sys.stderr)
        if stale_files:
            rel_list = ", ".join(str(p.relative_to(root)) for p in stale_files)
            print(
                f"Glossary is stale ({rel_list}). Run python scripts/terminology.py --write",
                file=sys.stderr,
            )
            return 1
    except (ValueError, OSError, yaml.YAMLError) as exc:
        print(f"Terminology error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
