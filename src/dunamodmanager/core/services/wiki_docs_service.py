"""Service for discovering, parsing, and resolving local wiki documentation.

Reads documentation files from the bundled/local `docs/wiki/` directory,
extracts structural navigation hierarchies from `_Sidebar.md`, and validates
intra-doc navigation targets safely against path traversal vulnerabilities.
"""

from __future__ import annotations

import logging
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

logger = logging.getLogger(__name__)

_RE_SIDEBAR_HEADER = re.compile(r"^###\s+(?:[^\w\s]+\s*)?(?P<title>.+)$")
_RE_SIDEBAR_LINK = re.compile(r"^\s*[*+-]\s+\[(?P<title>[^\]]+)\]\((?P<target>[^\)]+)\)\s*$")


@dataclass(frozen=True)
class WikiTopic:
    """Represents a single documentation topic / page in the wiki navigation tree."""

    title: str
    filename: str
    path: Path


@dataclass
class WikiCategory:
    """Represents a category / section of documentation topics."""

    title: str
    topics: list[WikiTopic] = field(default_factory=list)


class WikiDocsService:
    """Discovers and parses local wiki documentation."""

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

    @classmethod
    def parse_sidebar(cls, wiki_dir: Path) -> list[WikiCategory]:
        """Parses `_Sidebar.md` into ordered categories and topics.

        If `_Sidebar.md` is absent or unparseable, falls back to an alphabetical
        scan of all `.md` files in `wiki_dir`.
        """
        sidebar_file = wiki_dir / "_Sidebar.md"
        if not sidebar_file.is_file():
            return cls._scan_all_topics_fallback(wiki_dir)

        try:
            content = sidebar_file.read_text(encoding="utf-8", errors="replace")
        except Exception as e:
            logger.warning("Failed reading wiki sidebar %s: %s", sidebar_file, e)
            return cls._scan_all_topics_fallback(wiki_dir)

        categories: list[WikiCategory] = []
        current_category: WikiCategory | None = None

        for line in content.splitlines():
            line_str = line.strip()
            if not line_str:
                continue

            header_match = _RE_SIDEBAR_HEADER.match(line_str)
            if header_match:
                cat_title = header_match.group("title").strip()
                current_category = WikiCategory(title=cat_title)
                categories.append(current_category)
                continue

            link_match = _RE_SIDEBAR_LINK.match(line_str)
            if link_match:
                title = link_match.group("title").strip()
                raw_target = link_match.group("target").strip()
                # Discard anchors for file resolution
                file_target = raw_target.split("#", 1)[0].strip()
                if not file_target:
                    continue

                topic_path = cls.resolve_doc_path(wiki_dir, file_target)
                if topic_path:
                    topic = WikiTopic(
                        title=title,
                        filename=file_target,
                        path=topic_path,
                    )
                    if current_category is None:
                        current_category = WikiCategory(title="Documentation")
                        categories.append(current_category)
                    current_category.topics.append(topic)

        if not categories or not any(c.topics for c in categories):
            return cls._scan_all_topics_fallback(wiki_dir)

        return categories

    @classmethod
    def _scan_all_topics_fallback(cls, wiki_dir: Path) -> list[WikiCategory]:
        """Scans all *.md files in the wiki directory and returns an alphabetical list."""
        topics: list[WikiTopic] = []
        for p in sorted(wiki_dir.glob("*.md")):
            # Ignore hidden or sidebar/footer files
            if p.name.startswith("_") or p.name.startswith("."):
                continue
            title = p.stem.replace("-", " ").replace("_", " ").title()
            topics.append(WikiTopic(title=title, filename=p.name, path=p))

        if not topics:
            return []
        return [WikiCategory(title="Documentation", topics=topics)]

    @classmethod
    def resolve_doc_path(
        cls,
        wiki_dir: Path,
        target: str,
        current_file: Path | None = None,
    ) -> Path | None:
        """Safely resolves an internal documentation path relative to wiki_dir or current_file.

        Guards against directory traversal by verifying resolved path is within
        the allowable directory tree.
        """
        # Strip anchor fragment
        clean_target = target.split("#", 1)[0].strip()
        if not clean_target:
            return current_file if (current_file and current_file.is_file()) else None

        base_dir = current_file.parent if (current_file and current_file.is_file()) else wiki_dir
        resolved = (base_dir / clean_target).resolve()

        # Check safety: must be relative to wiki_dir or a valid markdown document in repository
        is_safe = False
        if resolved.is_relative_to(wiki_dir.resolve()):
            is_safe = True
        else:
            dev_root = Path(__file__).resolve().parents[4]
            if (
                resolved.suffix.lower() == ".md"
                and resolved.is_relative_to(dev_root)
                and not any(part.startswith(".") for part in resolved.parts)
            ):
                is_safe = True

        if not is_safe:
            logger.warning("Blocked path traversal attempt in wiki doc link: %s", target)
            return None

        if resolved.is_file():
            return resolved

        # Try appending .md if not specified
        if not resolved.suffix:
            with_md = resolved.with_suffix(".md")
            if with_md.is_file() and with_md.is_relative_to(wiki_dir.resolve()):
                return with_md

        return None

    @classmethod
    def read_doc_content(cls, doc_path: Path) -> str:
        """Reads markdown document content safely with UTF-8 decoding."""
        try:
            return doc_path.read_text(encoding="utf-8", errors="replace")
        except Exception as e:
            logger.error("Failed reading wiki document %s: %s", doc_path, e)
            return f"# Document Not Found\n\nCould not load `{doc_path.name}`: {e}"
