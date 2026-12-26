"""Service for discovering, parsing, and resolving local wiki documentation.

Reads documentation files from the bundled/local `docs/wiki/` directory,
extracts structural navigation hierarchies from `_Sidebar.md`, resolves optional
localized pages under `docs/wiki/locales/<locale>/` with whole-page English
fallback, tracks reviewed English digests, and validates intra-doc navigation
targets safely against path traversal vulnerabilities.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from dunamodmanager.core.i18n.manager import DEFAULT_LOCALE
from dunamodmanager.core.i18n.owners import valid_locale

logger = logging.getLogger(__name__)

_RE_SIDEBAR_HEADER = re.compile(r"^###\s+(?:[^\w\s]+\s*)?(?P<title>.+)$")
_RE_SIDEBAR_LINK = re.compile(r"^\s*[*+-]\s+\[(?P<title>[^\]]+)\]\((?P<target>[^\)]+)\)\s*$")
_RE_HEADING = re.compile(r"^[ ]{0,3}#{1,6}\s+(?P<text>.+?)(?:\s+#+\s*)?$")
_RE_EXPLICIT_ANCHOR = re.compile(
    r"""(?:<a\b[^>]*\b(?:id|name)\s*=\s*["'](?P<html_id>[^"']+)["'][^>]*>|\{#(?P<md_id>[A-Za-z0-9_-]+)\})"""
)
_RE_FENCE = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})")
_RE_INLINE_LINK = re.compile(
    r"(?P<code>(?<!\\)(?P<ticks>`+)(?!`).*?(?<!`)(?P=ticks)(?!`))"
    r"|(?P<link>(?P<bang>!?)\[(?:`[^`\n]*`|\\.|[^\[\]\n])*\]\((?P<dest>[^)\n]+)\))"
)
_RE_SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")

LOCALES_DIR_NAME = "locales"
NAVIGATION_FILENAME = "navigation.json"
MANIFEST_FILENAME = "manifest.json"
MANIFEST_VERSION = 1
ALLOWED_NAVIGATION_KEYS: frozenset[str] = frozenset({"version", "categories", "pages"})
GENERATED_PAGE_IDS: frozenset[str] = frozenset({"Glossary"})


def _slugify_id(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", text.strip().lower()).strip("_")


def _github_heading_slug(heading: str) -> str:
    cleaned = re.sub(r"\{#[A-Za-z0-9_-]+\}\s*$", "", heading).strip()
    cleaned = re.sub(r"<[^>]+>", "", cleaned)
    cleaned = re.sub(r"[^\w\s-]", "", cleaned.lower())
    cleaned = re.sub(r"\s+", "-", cleaned.strip())
    return cleaned


def _unique_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate JSON property '{key}'")
        result[key] = value
    return result


@dataclass(frozen=True)
class WikiTopic:
    """Represents a single documentation topic / page in the wiki navigation tree."""

    title: str
    filename: str
    path: Path
    page_id: str = ""
    english_title: str = ""

    def __post_init__(self) -> None:
        if not self.page_id:
            object.__setattr__(self, "page_id", Path(self.filename).stem)
        if not self.english_title:
            object.__setattr__(self, "english_title", self.title)


@dataclass
class WikiCategory:
    """Represents a category / section of documentation topics."""

    title: str
    topics: list[WikiTopic] = field(default_factory=list)
    category_id: str = ""
    english_title: str = ""

    def __post_init__(self) -> None:
        if not self.english_title:
            self.english_title = self.title
        if not self.category_id:
            self.category_id = _slugify_id(self.english_title)


@dataclass(frozen=True)
class ResolvedWikiPage:
    """Result of resolving a canonical wiki page for a requested locale."""

    page_id: str
    filename: str
    canonical_path: Path
    resolved_path: Path
    requested_locale: str
    resolved_locale: str
    content: str
    status: str  # "english" | "current" | "outdated" | "fallback"
    fallback_reason: str | None = None
    anchor: str | None = None


@dataclass(frozen=True)
class HelpLocaleValidation:
    """Validation and freshness summary for one localized Help directory."""

    locale: str
    errors: tuple[str, ...]
    current: tuple[str, ...]
    outdated: tuple[str, ...]
    withdrawn: tuple[str, ...]
    missing: tuple[str, ...]
    generated: tuple[str, ...] = ()


class WikiDocsService:
    """Discovers, resolves, and validates local wiki documentation."""

    @staticmethod
    def resolve_wiki_dir(candidate_dir: Path | str | None = None) -> Path | None:
        """Locates the local wiki directory.

        Searches candidate override, repo root (development), and standard system
        locations in sequence.
        """
        if candidate_dir:
            p = Path(candidate_dir).resolve()
            if p.is_dir() and (p / "Home.md").is_file():
                return p

        # 1. Development tree: <project_root>/docs/wiki
        dev_root = Path(__file__).resolve().parents[4]
        dev_wiki = dev_root / "docs" / "wiki"
        if dev_wiki.is_dir() and (dev_wiki / "Home.md").is_file():
            return dev_wiki

        # 2. XDG_DATA_DIRS or system package doc locations
        sys_candidates = [
            Path(sys.prefix) / "share" / "doc" / "dunamodmanager" / "wiki",
            Path("/usr/share/doc/dunamodmanager/wiki"),
            Path("/usr/local/share/doc/dunamodmanager/wiki"),
        ]
        xdg_data = os.environ.get("XDG_DATA_DIRS", "/usr/local/share:/usr/share")
        for data_dir in xdg_data.split(":"):
            if data_dir.strip():
                sys_candidates.append(Path(data_dir.strip()) / "doc" / "dunamodmanager" / "wiki")

        for candidate in sys_candidates:
            if candidate.is_dir() and (candidate / "Home.md").is_file():
                return candidate.resolve()

        # 3. Fallback: Any directory containing .md files in dev_wiki if Home.md is absent
        if dev_wiki.is_dir() and any(dev_wiki.glob("*.md")):
            return dev_wiki

        return None

    @staticmethod
    def english_digest(path: Path) -> str:
        """Compute canonical SHA-256 hex digest of an English Markdown source page."""
        normalized = path.read_text(encoding="utf-8").replace("\r\n", "\n")
        return hashlib.sha256(normalized.encode("utf-8")).hexdigest()

    @classmethod
    def _locales_root(cls, wiki_dir: Path) -> Path | None:
        wiki_root = wiki_dir.resolve()
        candidate = wiki_root / LOCALES_DIR_NAME
        try:
            resolved = candidate.resolve()
        except OSError:
            return None
        if resolved != wiki_root / LOCALES_DIR_NAME or not resolved.is_relative_to(wiki_root):
            logger.warning("Blocked wiki locales directory traversal outside %s", wiki_root)
            return None
        return resolved

    @classmethod
    def _locale_dir(cls, wiki_dir: Path, locale: str | None) -> Path | None:
        if not locale or locale == DEFAULT_LOCALE or not valid_locale(locale):
            return None
        base = cls._locales_root(wiki_dir)
        if base is None:
            return None
        candidate = base / locale
        try:
            resolved = candidate.resolve()
        except OSError:
            return None
        if resolved != base / locale or not resolved.is_relative_to(base):
            logger.warning("Blocked wiki locale directory traversal for %r", locale)
            return None
        if not resolved.is_dir():
            return None
        return resolved

    @classmethod
    def _contained_file(cls, directory: Path, filename: str) -> Path | None:
        base = directory.resolve()
        candidate = directory / filename
        try:
            resolved = candidate.resolve()
        except OSError:
            return None
        if resolved != base / filename or not resolved.is_relative_to(base):
            logger.warning("Blocked wiki file traversal for %s inside %s", filename, directory)
            return None
        if not resolved.is_file():
            return None
        return resolved

    @classmethod
    def _read_locale_json(cls, locale_dir: Path, filename: str) -> dict[str, Any] | None:
        path = cls._contained_file(locale_dir, filename)
        if path is None:
            return None
        try:
            raw = path.read_text(encoding="utf-8")
            data = json.loads(raw, object_pairs_hook=_unique_json_object)
            if isinstance(data, dict):
                return data
            logger.warning("Invalid wiki locale JSON in %s: root must be an object", path)
        except Exception as exc:
            logger.warning("Failed reading wiki locale JSON %s: %s", path, exc)
        return None

    @classmethod
    def _load_navigation_labels(
        cls, wiki_dir: Path, locale: str | None
    ) -> tuple[dict[str, str], dict[str, str]]:
        locale_dir = cls._locale_dir(wiki_dir, locale)
        if locale_dir is None:
            return {}, {}
        data = cls._read_locale_json(locale_dir, NAVIGATION_FILENAME)
        if not data:
            return {}, {}
        raw_cats = data.get("categories")
        raw_pages = data.get("pages")
        categories = (
            {
                k: v.strip()
                for k, v in raw_cats.items()
                if isinstance(k, str) and isinstance(v, str) and v.strip()
            }
            if isinstance(raw_cats, dict)
            else {}
        )
        pages = (
            {
                k: v.strip()
                for k, v in raw_pages.items()
                if isinstance(k, str) and isinstance(v, str) and v.strip()
            }
            if isinstance(raw_pages, dict)
            else {}
        )
        return categories, pages

    @classmethod
    def _load_manifest(cls, locale_dir: Path) -> dict[str, dict[str, Any]]:
        data = cls._read_locale_json(locale_dir, MANIFEST_FILENAME)
        if not data or data.get("version") != MANIFEST_VERSION:
            return {}
        if data.get("locale") not in (None, locale_dir.name):
            logger.warning(
                "Ignoring wiki manifest %s: locale %r does not match %r",
                locale_dir / MANIFEST_FILENAME,
                data.get("locale"),
                locale_dir.name,
            )
            return {}
        pages = data.get("pages")
        if not isinstance(pages, dict):
            return {}
        return {
            page_id: entry
            for page_id, entry in pages.items()
            if isinstance(page_id, str) and isinstance(entry, dict)
        }

    @classmethod
    def parse_sidebar(cls, wiki_dir: Path, locale: str | None = None) -> list[WikiCategory]:
        """Parses `_Sidebar.md` into ordered categories and topics.

        English `_Sidebar.md` is always the ordering authority. Optional locale
        navigation labels in `locales/<locale>/navigation.json` override display
        titles while preserving English titles for bilingual search and fallback.
        """
        cat_labels, page_labels = cls._load_navigation_labels(wiki_dir, locale)
        sidebar_file = wiki_dir / "_Sidebar.md"
        if not sidebar_file.is_file():
            return cls._scan_all_topics_fallback(
                wiki_dir, cat_labels=cat_labels, page_labels=page_labels
            )

        try:
            content = sidebar_file.read_text(encoding="utf-8", errors="replace")
        except Exception as e:
            logger.warning("Failed reading wiki sidebar %s: %s", sidebar_file, e)
            return cls._scan_all_topics_fallback(
                wiki_dir, cat_labels=cat_labels, page_labels=page_labels
            )

        categories: list[WikiCategory] = []
        current_category: WikiCategory | None = None

        for line in content.splitlines():
            line_str = line.strip()
            if not line_str:
                continue

            header_match = _RE_SIDEBAR_HEADER.match(line_str)
            if header_match:
                english_cat = header_match.group("title").strip()
                cat_id = _slugify_id(english_cat)
                localized_cat = cat_labels.get(cat_id) or cat_labels.get(english_cat) or english_cat
                current_category = WikiCategory(
                    title=localized_cat,
                    category_id=cat_id,
                    english_title=english_cat,
                )
                categories.append(current_category)
                continue

            link_match = _RE_SIDEBAR_LINK.match(line_str)
            if link_match:
                english_title = link_match.group("title").strip()
                raw_target = link_match.group("target").strip()
                file_target = raw_target.split("#", 1)[0].strip()
                if not file_target:
                    continue

                topic_path = cls.resolve_doc_path(wiki_dir, file_target)
                if topic_path:
                    page_id = topic_path.stem
                    localized_title = page_labels.get(page_id) or english_title
                    topic = WikiTopic(
                        title=localized_title,
                        filename=file_target,
                        path=topic_path,
                        page_id=page_id,
                        english_title=english_title,
                    )
                    if current_category is None:
                        fallback_cat = cat_labels.get("documentation", "Documentation")
                        current_category = WikiCategory(
                            title=fallback_cat,
                            category_id="documentation",
                            english_title="Documentation",
                        )
                        categories.append(current_category)
                    current_category.topics.append(topic)

        if not categories or not any(c.topics for c in categories):
            return cls._scan_all_topics_fallback(
                wiki_dir, cat_labels=cat_labels, page_labels=page_labels
            )

        return categories

    @classmethod
    def _scan_all_topics_fallback(
        cls,
        wiki_dir: Path,
        *,
        cat_labels: dict[str, str] | None = None,
        page_labels: dict[str, str] | None = None,
    ) -> list[WikiCategory]:
        """Scans all *.md files in the wiki directory and returns an alphabetical list."""
        labels = page_labels or {}
        cats = cat_labels or {}
        topics: list[WikiTopic] = []
        for p in sorted(wiki_dir.glob("*.md")):
            if p.name.startswith("_") or p.name.startswith("."):
                continue
            english_title = p.stem.replace("-", " ").replace("_", " ").title()
            localized_title = labels.get(p.stem) or english_title
            topics.append(
                WikiTopic(
                    title=localized_title,
                    filename=p.name,
                    path=p,
                    page_id=p.stem,
                    english_title=english_title,
                )
            )

        if not topics:
            return []
        return [
            WikiCategory(
                title=cats.get("documentation", "Documentation"),
                topics=topics,
                category_id="documentation",
                english_title="Documentation",
            )
        ]

    @classmethod
    def _is_allowed_doc_path(cls, resolved: Path, wiki_root: Path) -> bool:
        if resolved.is_relative_to(wiki_root):
            return True
        dev_root = Path(__file__).resolve().parents[4]
        return (
            resolved.suffix.lower() == ".md"
            and resolved.is_relative_to(dev_root)
            and not any(part.startswith(".") for part in resolved.parts)
        )

    @classmethod
    def resolve_doc_path(
        cls,
        wiki_dir: Path,
        target: str,
        current_file: Path | None = None,
    ) -> Path | None:
        """Safely resolves an internal documentation path relative to wiki_dir or current_file.

        Guards against directory traversal by verifying resolved path is within
        the allowable directory tree. Links inside `locales/<locale>/` resolve
        relative to the canonical `wiki_dir` root so links use stable page IDs.
        """
        clean_target = target.split("#", 1)[0].strip()
        if not clean_target:
            if not current_file:
                return None
            resolved_current = current_file.resolve()
            return (
                resolved_current
                if resolved_current.is_relative_to(wiki_dir.resolve())
                and resolved_current.is_file()
                else None
            )

        wiki_root = wiki_dir.resolve()
        locales_root = cls._locales_root(wiki_root)
        in_locales = False
        if current_file and current_file.is_file():
            resolved_current = current_file.resolve()
            if locales_root is not None:
                in_locales = resolved_current.is_relative_to(locales_root)
            else:
                raw_locales = wiki_root / LOCALES_DIR_NAME
                in_locales = current_file.is_relative_to(raw_locales) or (
                    resolved_current.is_relative_to(raw_locales.resolve())
                )
        if current_file and current_file.is_file() and not in_locales:
            base_dir = current_file.parent
        else:
            base_dir = wiki_root

        resolved = (base_dir / clean_target).resolve()

        if not cls._is_allowed_doc_path(resolved, wiki_root):
            logger.warning("Blocked path traversal attempt in wiki doc link: %s", target)
            return None

        if resolved.is_file():
            return resolved

        if not resolved.suffix:
            try:
                with_md = resolved.with_suffix(".md").resolve()
            except OSError:
                return None
            if not with_md.is_relative_to(wiki_root):
                logger.warning("Blocked path traversal attempt in wiki doc link: %s", target)
                return None
            if with_md.is_file():
                return with_md

        return None

    @classmethod
    def resolve_page(
        cls,
        wiki_dir: Path,
        page_target: str | Path,
        locale: str | None = None,
        *,
        current_file: Path | None = None,
        force_english: bool = False,
    ) -> ResolvedWikiPage | None:
        """Resolve a canonical page target for a locale with whole-page English fallback."""
        requested_locale = locale if (locale and valid_locale(locale)) else DEFAULT_LOCALE
        anchor: str | None = None
        wiki_root = wiki_dir.resolve()
        locales_root = cls._locales_root(wiki_root)

        if isinstance(page_target, Path):
            try:
                canonical_path = page_target.resolve()
            except OSError:
                return None
            if not canonical_path.is_file():
                return None
        else:
            raw_target = page_target.strip()
            path_part, hash_sep, fragment = raw_target.partition("#")
            if hash_sep and fragment.strip():
                anchor = fragment.strip()
            resolved = cls.resolve_doc_path(wiki_dir, path_part, current_file=current_file)
            if resolved is None:
                return None
            canonical_path = resolved

        if locales_root is not None and canonical_path.is_relative_to(locales_root):
            remapped = cls.resolve_doc_path(wiki_dir, canonical_path.name)
            if remapped is None:
                return None
            canonical_path = remapped

        if not cls._is_allowed_doc_path(canonical_path, wiki_root):
            logger.warning("Blocked path traversal attempt in wiki page target: %s", page_target)
            return None

        page_id = canonical_path.stem
        filename = canonical_path.name

        try:
            english_content = canonical_path.read_text(encoding="utf-8")
        except Exception as exc:
            logger.error("Failed reading canonical wiki document %s: %s", canonical_path, exc)
            return None

        if force_english or requested_locale == DEFAULT_LOCALE:
            return ResolvedWikiPage(
                page_id=page_id,
                filename=filename,
                canonical_path=canonical_path,
                resolved_path=canonical_path,
                requested_locale=requested_locale,
                resolved_locale=DEFAULT_LOCALE,
                content=english_content,
                status="english",
                anchor=anchor,
            )

        locale_dir = cls._locale_dir(wiki_dir, requested_locale)
        if locale_dir is None:
            return ResolvedWikiPage(
                page_id=page_id,
                filename=filename,
                canonical_path=canonical_path,
                resolved_path=canonical_path,
                requested_locale=requested_locale,
                resolved_locale=DEFAULT_LOCALE,
                content=english_content,
                status="fallback",
                fallback_reason="missing",
                anchor=anchor,
            )

        manifest = cls._load_manifest(locale_dir)
        manifest_entry = manifest.get(page_id)
        if isinstance(manifest_entry, dict) and manifest_entry.get("withdrawn") is True:
            return ResolvedWikiPage(
                page_id=page_id,
                filename=filename,
                canonical_path=canonical_path,
                resolved_path=canonical_path,
                requested_locale=requested_locale,
                resolved_locale=DEFAULT_LOCALE,
                content=english_content,
                status="fallback",
                fallback_reason="withdrawn",
                anchor=anchor,
            )

        translated_path = cls._contained_file(locale_dir, filename)
        if translated_path is None:
            return ResolvedWikiPage(
                page_id=page_id,
                filename=filename,
                canonical_path=canonical_path,
                resolved_path=canonical_path,
                requested_locale=requested_locale,
                resolved_locale=DEFAULT_LOCALE,
                content=english_content,
                status="fallback",
                fallback_reason="missing",
                anchor=anchor,
            )

        try:
            translated_content = translated_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            logger.warning(
                "Falling back to English for unreadable translated wiki page %s: %s",
                translated_path,
                exc,
            )
            return ResolvedWikiPage(
                page_id=page_id,
                filename=filename,
                canonical_path=canonical_path,
                resolved_path=canonical_path,
                requested_locale=requested_locale,
                resolved_locale=DEFAULT_LOCALE,
                content=english_content,
                status="fallback",
                fallback_reason="unreadable",
                anchor=anchor,
            )

        if not translated_content.strip():
            logger.warning(
                "Falling back to English for empty translated wiki page %s", translated_path
            )
            return ResolvedWikiPage(
                page_id=page_id,
                filename=filename,
                canonical_path=canonical_path,
                resolved_path=canonical_path,
                requested_locale=requested_locale,
                resolved_locale=DEFAULT_LOCALE,
                content=english_content,
                status="fallback",
                fallback_reason="invalid",
                anchor=anchor,
            )

        if page_id in GENERATED_PAGE_IDS:
            status = "current"
        else:
            current_digest = hashlib.sha256(
                english_content.replace("\r\n", "\n").encode("utf-8")
            ).hexdigest()
            reviewed_digest = (
                manifest_entry.get("english_sha256") if isinstance(manifest_entry, dict) else None
            )
            status = "current" if reviewed_digest == current_digest else "outdated"

        return ResolvedWikiPage(
            page_id=page_id,
            filename=filename,
            canonical_path=canonical_path,
            resolved_path=translated_path,
            requested_locale=requested_locale,
            resolved_locale=requested_locale,
            content=translated_content,
            status=status,
            anchor=anchor,
        )

    @classmethod
    def extract_anchors(cls, markdown_text: str) -> set[str]:
        """Extract heading slugs and explicit stable anchors from Markdown content."""
        return set(cls.anchor_lines(markdown_text))

    @classmethod
    def anchor_lines(cls, markdown_text: str) -> dict[str, int]:
        """Map each stable identifier and heading slug to its first source line."""
        anchors: dict[str, int] = {}
        slug_counts: dict[str, int] = {}
        in_fence = False
        fence_char = ""
        fence_len = 0

        for index, line in enumerate(markdown_text.splitlines()):
            stripped = line.rstrip("\r\n")
            if in_fence:
                if re.match(
                    rf"^[ ]{{0,3}}{re.escape(fence_char)}{{{fence_len},}}[ \t]*$", stripped
                ):
                    in_fence = False
                continue
            fence_match = _RE_FENCE.match(stripped)
            if fence_match:
                marker = fence_match.group(1)
                if marker[0] != "`" or "`" not in stripped[fence_match.end() :]:
                    in_fence = True
                    fence_char = marker[0]
                    fence_len = len(marker)
                    continue

            for explicit in _RE_EXPLICIT_ANCHOR.finditer(stripped):
                anchor_id = explicit.group("html_id") or explicit.group("md_id")
                if anchor_id:
                    anchors.setdefault(anchor_id.strip().lower(), index)

            heading_match = _RE_HEADING.match(stripped)
            if heading_match:
                base_slug = _github_heading_slug(heading_match.group("text"))
                if base_slug:
                    count = slug_counts.get(base_slug, 0)
                    slug_counts[base_slug] = count + 1
                    anchors.setdefault(base_slug if count == 0 else f"{base_slug}-{count}", index)

        return anchors

    @classmethod
    def _extract_markdown_targets(cls, markdown_text: str) -> list[tuple[bool, str]]:
        targets: list[tuple[bool, str]] = []
        in_fence = False
        fence_char = ""
        fence_len = 0

        for line in markdown_text.splitlines():
            stripped = line.rstrip("\r\n")
            if in_fence:
                if re.match(
                    rf"^[ ]{{0,3}}{re.escape(fence_char)}{{{fence_len},}}[ \t]*$", stripped
                ):
                    in_fence = False
                continue
            fence_match = _RE_FENCE.match(stripped)
            if fence_match:
                marker = fence_match.group(1)
                if marker[0] != "`" or "`" not in stripped[fence_match.end() :]:
                    in_fence = True
                    fence_char = marker[0]
                    fence_len = len(marker)
                    continue

            for match in _RE_INLINE_LINK.finditer(stripped):
                if match.group("code") is not None:
                    continue
                raw_dest = match.group("dest").strip()
                if raw_dest.startswith("<") and ">" in raw_dest:
                    dest = raw_dest[1 : raw_dest.index(">")].strip()
                else:
                    dest = raw_dest.split(None, 1)[0].strip() if raw_dest else ""
                if dest:
                    targets.append((bool(match.group("bang")), dest))
        return targets

    @classmethod
    def validate_localized_wiki(
        cls, wiki_dir: Path, locale: str | None = None
    ) -> list[HelpLocaleValidation]:
        """Validate all (or one) localized Help directories under `docs/wiki/locales/`."""
        wiki_root = wiki_dir.resolve()
        raw_locales_root = wiki_root / LOCALES_DIR_NAME
        if not raw_locales_root.exists() and not raw_locales_root.is_symlink():
            return []
        locales_root = cls._locales_root(wiki_root)
        if locales_root is None:
            return [
                HelpLocaleValidation(
                    locale=locale or LOCALES_DIR_NAME,
                    errors=(f"{LOCALES_DIR_NAME}: escapes wiki directory",),
                    current=(),
                    outdated=(),
                    withdrawn=(),
                    missing=(),
                )
            ]
        if not locales_root.is_dir():
            return []

        english_pages = {
            p.stem: p
            for p in sorted(wiki_root.glob("*.md"))
            if p.is_file() and not p.name.startswith(("_", "."))
        }
        manual_english_pages = {
            pid: p for pid, p in english_pages.items() if pid not in GENERATED_PAGE_IDS
        }
        english_digests = {pid: cls.english_digest(p) for pid, p in english_pages.items()}
        english_anchors = {}
        incoming_fragments: dict[str, set[str]] = {}
        for pid, page in english_pages.items():
            text = page.read_text(encoding="utf-8")
            english_anchors[pid] = cls.extract_anchors(text)
            for is_image, dest in cls._extract_markdown_targets(text):
                path_part, _, fragment = dest.partition("#")
                if is_image or not path_part or not fragment or _RE_SCHEME.match(dest):
                    continue
                target = cls.resolve_doc_path(wiki_root, path_part)
                if target and target.parent == wiki_root:
                    incoming_fragments.setdefault(target.stem, set()).add(fragment.lower())

        english_categories: set[str] | None = None
        if (wiki_root / "_Sidebar.md").is_file():
            english_categories = {cat.category_id for cat in cls.parse_sidebar(wiki_root)}

        if locale is not None:
            locale_names = [locale]
        else:
            locale_names = sorted(
                entry.name
                for entry in locales_root.iterdir()
                if not entry.name.startswith(".") and (entry.is_dir() or entry.is_symlink())
            )

        results: list[HelpLocaleValidation] = []
        for loc in locale_names:
            errors: list[str] = []
            current: list[str] = []
            outdated: list[str] = []
            withdrawn: list[str] = []
            generated: list[str] = []

            if not valid_locale(loc) or loc == DEFAULT_LOCALE:
                errors.append(f"Invalid Help locale directory name: {loc!r}")
                results.append(
                    HelpLocaleValidation(
                        loc, tuple(errors), (), (), (), tuple(manual_english_pages)
                    )
                )
                continue

            locale_dir = locales_root / loc
            try:
                resolved_locale_dir = locale_dir.resolve()
            except OSError as exc:
                errors.append(f"Cannot resolve locale directory {loc}: {exc}")
                results.append(
                    HelpLocaleValidation(
                        loc, tuple(errors), (), (), (), tuple(manual_english_pages)
                    )
                )
                continue

            if resolved_locale_dir != locales_root / loc or not resolved_locale_dir.is_dir():
                errors.append(f"Locale directory escapes docs/wiki/locales/: {loc}")
                results.append(
                    HelpLocaleValidation(
                        loc, tuple(errors), (), (), (), tuple(manual_english_pages)
                    )
                )
                continue

            # Validate optional navigation.json
            nav_path = locale_dir / NAVIGATION_FILENAME
            if nav_path.exists() or nav_path.is_symlink():
                contained_nav = cls._contained_file(locale_dir, NAVIGATION_FILENAME)
                if contained_nav is None:
                    errors.append(f"{loc}/{NAVIGATION_FILENAME}: escapes locale directory")
                else:
                    try:
                        nav_data = json.loads(
                            contained_nav.read_text(encoding="utf-8"),
                            object_pairs_hook=_unique_json_object,
                        )
                        if not isinstance(nav_data, dict):
                            errors.append(
                                f"{loc}/{NAVIGATION_FILENAME}: root must be a JSON object"
                            )
                        else:
                            for key in sorted(nav_data):
                                if key not in ALLOWED_NAVIGATION_KEYS:
                                    errors.append(
                                        f"{loc}/{NAVIGATION_FILENAME}: "
                                        f"unknown top-level key '{key}'"
                                    )
                            for section in ("categories", "pages"):
                                val = nav_data.get(section)
                                if val is not None and (
                                    not isinstance(val, dict)
                                    or not all(
                                        isinstance(k, str) and isinstance(v, str) and v.strip()
                                        for k, v in val.items()
                                    )
                                ):
                                    errors.append(
                                        f"{loc}/{NAVIGATION_FILENAME}: '{section}' "
                                        "must map strings to non-empty strings"
                                    )
                            if english_categories is not None and isinstance(
                                nav_data.get("categories"), dict
                            ):
                                for cid in nav_data["categories"]:
                                    if cid not in english_categories:
                                        errors.append(
                                            f"{loc}/{NAVIGATION_FILENAME}: "
                                            f"unknown category ID '{cid}'"
                                        )
                            if isinstance(nav_data.get("pages"), dict):
                                for pid in nav_data["pages"]:
                                    if pid not in english_pages:
                                        errors.append(
                                            f"{loc}/{NAVIGATION_FILENAME}: unknown page ID '{pid}'"
                                        )
                    except (OSError, ValueError, json.JSONDecodeError) as exc:
                        errors.append(f"{loc}/{NAVIGATION_FILENAME}: {exc}")

            # Validate optional manifest.json
            manifest_pages: dict[str, dict[str, Any]] = {}
            manifest_path = locale_dir / MANIFEST_FILENAME
            if manifest_path.exists() or manifest_path.is_symlink():
                contained_manifest = cls._contained_file(locale_dir, MANIFEST_FILENAME)
                if contained_manifest is None:
                    errors.append(f"{loc}/{MANIFEST_FILENAME}: escapes locale directory")
                else:
                    try:
                        mdata = json.loads(
                            contained_manifest.read_text(encoding="utf-8"),
                            object_pairs_hook=_unique_json_object,
                        )
                        if not isinstance(mdata, dict) or mdata.get("version") != MANIFEST_VERSION:
                            errors.append(
                                f"{loc}/{MANIFEST_FILENAME}: "
                                f"expected object with version={MANIFEST_VERSION}"
                            )
                        elif mdata.get("locale") not in (None, loc):
                            errors.append(
                                f"{loc}/{MANIFEST_FILENAME}: "
                                f"locale '{mdata.get('locale')}' does not match '{loc}'"
                            )
                        elif not isinstance(mdata.get("pages"), dict):
                            errors.append(f"{loc}/{MANIFEST_FILENAME}: 'pages' must be an object")
                        else:
                            for pid, entry in mdata["pages"].items():
                                if pid in GENERATED_PAGE_IDS:
                                    errors.append(
                                        f"{loc}/{MANIFEST_FILENAME}: generated page '{pid}' "
                                        "is managed by terminology tooling"
                                    )
                                elif pid not in english_pages:
                                    errors.append(
                                        f"{loc}/{MANIFEST_FILENAME}: unknown page ID '{pid}'"
                                    )
                                elif not isinstance(entry, dict):
                                    errors.append(
                                        f"{loc}/{MANIFEST_FILENAME}: "
                                        f"entry for '{pid}' must be an object"
                                    )
                                else:
                                    digest = entry.get("english_sha256")
                                    if digest is not None and (
                                        not isinstance(digest, str)
                                        or not re.fullmatch(r"[0-9a-f]{64}", digest)
                                    ):
                                        errors.append(
                                            f"{loc}/{MANIFEST_FILENAME}: "
                                            f"invalid english_sha256 for '{pid}'"
                                        )
                                    if "withdrawn" in entry and not isinstance(
                                        entry["withdrawn"], bool
                                    ):
                                        errors.append(
                                            f"{loc}/{MANIFEST_FILENAME}: "
                                            f"'withdrawn' must be boolean for '{pid}'"
                                        )
                                    manifest_pages[pid] = entry
                    except (OSError, ValueError, json.JSONDecodeError) as exc:
                        errors.append(f"{loc}/{MANIFEST_FILENAME}: {exc}")

            # Validate translated Markdown files
            translated_anchors: dict[str, set[str]] = {}
            translated_contents: dict[str, str] = {}
            present_pages: set[str] = set()
            disk_pages: set[str] = set()

            for entry in sorted(locale_dir.iterdir()):
                if entry.name in {NAVIGATION_FILENAME, MANIFEST_FILENAME} or entry.name.startswith(
                    "."
                ):
                    continue
                if entry.suffix != ".md":
                    errors.append(f"{loc}/{entry.name}: unexpected non-Markdown file")
                    continue
                contained = cls._contained_file(locale_dir, entry.name)
                if contained is None:
                    errors.append(f"{loc}/{entry.name}: escapes locale directory")
                    continue
                pid = entry.stem
                if pid not in english_pages:
                    errors.append(f"{loc}/{entry.name}: no matching English page '{entry.name}'")
                    continue
                disk_pages.add(pid)
                try:
                    text = contained.read_text(encoding="utf-8")
                except (OSError, UnicodeDecodeError) as exc:
                    errors.append(f"{loc}/{entry.name}: unreadable UTF-8 ({exc})")
                    continue
                if not text.strip():
                    errors.append(f"{loc}/{entry.name}: empty translated page")
                    continue
                translated_contents[pid] = text
                translated_anchors[pid] = cls.extract_anchors(text)

                if pid in GENERATED_PAGE_IDS:
                    generated.append(pid)
                    continue

                present_pages.add(pid)
                meta = manifest_pages.get(pid, {})
                if meta.get("withdrawn") is True:
                    withdrawn.append(pid)
                elif meta.get("english_sha256") == english_digests[pid]:
                    current.append(pid)
                else:
                    outdated.append(pid)

            for pid in sorted(manifest_pages):
                if pid not in disk_pages:
                    errors.append(
                        f"{loc}/{MANIFEST_FILENAME}: orphan entry '{pid}' "
                        f"has no translated file '{pid}.md'"
                    )

            # English fallback pages can link directly into translated sections.
            for pid, anchors in translated_anchors.items():
                if pid not in withdrawn:
                    for fragment in sorted(incoming_fragments.get(pid, set()) - anchors):
                        errors.append(
                            f"{loc}/{pid}.md: missing anchor '#{fragment}' linked from English Help"
                        )

            # Validate internal links, shared assets, and anchors in translated pages
            for pid, text in translated_contents.items():
                for is_image, dest in cls._extract_markdown_targets(text):
                    if _RE_SCHEME.match(dest) or dest.startswith("/"):
                        continue
                    path_part, hash_sep, fragment = dest.partition("#")
                    if is_image:
                        asset = (wiki_root / path_part).resolve()
                        if not asset.is_relative_to(wiki_root) or not asset.is_file():
                            errors.append(f"{loc}/{pid}.md: missing or invalid asset '{dest}'")
                        continue
                    if not path_part:
                        if hash_sep and fragment.lower() not in translated_anchors[pid]:
                            errors.append(f"{loc}/{pid}.md: broken anchor '#{fragment}'")
                        continue
                    target_path = cls.resolve_doc_path(wiki_root, path_part)
                    if target_path is None:
                        errors.append(f"{loc}/{pid}.md: broken link '{dest}'")
                        continue
                    if hash_sep and fragment:
                        target_pid = target_path.stem
                        target_anchors = (
                            translated_anchors[target_pid]
                            if target_pid in translated_anchors and target_pid not in withdrawn
                            else english_anchors.get(target_pid, set())
                        )
                        if fragment.lower() not in target_anchors:
                            errors.append(
                                f"{loc}/{pid}.md: broken fragment '{dest}' "
                                f"(missing anchor '#{fragment}')"
                            )

            missing = sorted(set(manual_english_pages) - present_pages)
            results.append(
                HelpLocaleValidation(
                    locale=loc,
                    errors=tuple(errors),
                    current=tuple(sorted(current)),
                    outdated=tuple(sorted(outdated)),
                    withdrawn=tuple(sorted(withdrawn)),
                    missing=tuple(missing),
                    generated=tuple(sorted(generated)),
                )
            )
        return results

    @classmethod
    def read_doc_content(cls, doc_path: Path) -> str:
        """Reads markdown document content safely with UTF-8 decoding."""
        try:
            return doc_path.read_text(encoding="utf-8", errors="replace")
        except Exception as e:
            logger.error("Failed reading wiki document %s: %s", doc_path, e)
            return f"# Document Not Found\n\nCould not load `{doc_path.name}`: {e}"
