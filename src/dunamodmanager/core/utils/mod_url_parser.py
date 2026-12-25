"""Flexible mod URL and freeform text parser for extracting mod and protocol links."""

import logging
import re
from dataclasses import dataclass
from urllib.parse import parse_qs, urlsplit

from dunamodmanager.core.models import ModSourceType
from dunamodmanager.core.utils.strings import parse_github_release_tag, parse_github_repo_url

logger = logging.getLogger(__name__)

# Regular expressions for Nexus Mods web URLs, NXM protocol URLs, and Thunderstore URLs
_MARKDOWN_LINK_RE = re.compile(
    r"\[(?P<title>[^\[\]\n]+)\]\((?P<url>(?:https?://|nxm://|ror2mm://)[^\s)]+)\)",
    re.IGNORECASE,
)

_NEXUS_WEB_URL_RE = re.compile(
    r"https?://(?:www\.|next\.)?nexusmods\.com/(?P<game>[a-zA-Z0-9_-]+)/mods/(?P<mod_id>\d+)"
    r"(?:/files/(?P<file_id>\d+))?"
    r"(?:[?#][^\s,;\"'<>]*)?",
    re.IGNORECASE,
)

_NXM_URL_RE = re.compile(
    r"nxm://(?P<game>[a-zA-Z0-9_-]+)/mods/(?P<mod_id>\d+)"
    r"(?:/files/(?P<file_id>\d+))?"
    r"(?:[?#][^\s,;\"'<>]*)?",
    re.IGNORECASE,
)

from dunamodmanager.core.utils.strings import ROR2MM_URI_PREFIX_PATTERN

_ROR2MM_URL_RE = re.compile(
    rf"{ROR2MM_URI_PREFIX_PATTERN}/(?P<version>[^/?#\s)]+)(?:/[^\s)]*)?",
    re.IGNORECASE,
)

_THUNDERSTORE_COMMUNITY_URL_RE = re.compile(
    r"https?://(?:www\.)?thunderstore\.io/c/(?P<community>[a-zA-Z0-9_\-]+)/p/(?P<namespace>[a-zA-Z0-9_\-]+)/(?P<name>[a-zA-Z0-9_\-]+)(?:/(?P<version>[^/?#\s)]+))?(?:/[^\s)]*)?",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class ParsedModLink:
    """Represents a discovered mod link from user text or URL lists."""

    game_domain: str
    source: ModSourceType
    provider_mod_id: str
    file_id: str | None = None
    title_hint: str | None = None
    original_url: str = ""
    community: str | None = None
    version: str | None = None


def _normalize_nexus_file_id(raw_value: str | None, url: str) -> str | None:
    """Validate and normalize a Nexus numeric file identifier."""
    if raw_value is None:
        return None
    cleaned = raw_value.strip()
    if not cleaned or not cleaned.isascii() or not cleaned.isdigit():
        raise ValueError(f"Invalid Nexus file_id in URL: {url}")
    normalized = cleaned.lstrip("0")
    if not normalized:
        raise ValueError(f"Invalid Nexus file_id in URL: {url}")
    return normalized


def _extract_nexus_file_id(url: str, path_file_id: str | None) -> str | None:
    """Extract Nexus file_id from path or query string, rejecting conflicting values."""
    path_fid = _normalize_nexus_file_id(path_file_id, url)
    query_values: set[str] = set()
    query = urlsplit(url).query
    if query:
        for key, values in parse_qs(query, keep_blank_values=True).items():
            if key.casefold() != "file_id":
                continue
            for raw_val in values:
                normalized = _normalize_nexus_file_id(raw_val, url)
                if normalized is not None:
                    query_values.add(normalized)
    if len(query_values) > 1:
        raise ValueError(f"Conflicting file_id query parameters in URL: {url}")
    query_fid = next(iter(query_values), None)
    if path_fid is not None and query_fid is not None and path_fid != query_fid:
        raise ValueError(
            f"Conflicting Nexus file_id values in URL (path={path_fid}, query={query_fid}): {url}"
        )
    return path_fid if path_fid is not None else query_fid


def _extract_title_from_line(line: str, url: str) -> str | None:
    """Attempt to extract a mod title from the text preceding a URL on the same line."""
    if not line:
        return None

    # Find the position of the URL in the line
    idx = line.find(url)
    if idx <= 0:
        return None

    prefix = line[:idx].strip()
    # Strip list markers like "- ", "* ", "1. ", "1) "
    prefix = re.sub(r"^[\s*\-+>]*(\d+[\.\)]\s*)?", "", prefix).strip()
    # Strip trailing punctuation / separators like ":", "-", "|", "—", "–"
    prefix = re.sub(r"[\s:\-|—–]+$", "", prefix).strip()

    # If it's a reasonable title length and doesn't look like another URL or command
    if 2 <= len(prefix) <= 100 and not prefix.startswith("http"):
        return prefix
    return None


def parse_mod_links(
    text: str, filter_game: str | None = None, *, max_matches: int | None = None
) -> list[ParsedModLink]:
    """Parse explicit upstream references without allocating IDs or guessing providers.

    Nexus links include their game domain and optional raw file ID. Other
    providers require a selected game context; Thunderstore communities and
    requested versions remain separate from library game and mod identities.
    """
    if not text or not text.strip():
        return []
    titles = {}
    for count, match in enumerate(_MARKDOWN_LINK_RE.finditer(text), 1):
        if max_matches is not None and count > max_matches:
            raise ValueError("Profile contains too many links")
        titles[match.group("url")] = match.group("title").strip()
    github_pattern = re.compile(
        r"https?://(?:www\.)?github\.com/[^\s/<>]+/[^\s)<>]+", re.IGNORECASE
    )
    matches = []
    for source, pattern in (
        (ModSourceType.NEXUS, _NEXUS_WEB_URL_RE),
        (ModSourceType.NEXUS, _NXM_URL_RE),
        (ModSourceType.THUNDERSTORE, _ROR2MM_URL_RE),
        (ModSourceType.THUNDERSTORE, _THUNDERSTORE_COMMUNITY_URL_RE),
        (ModSourceType.GITHUB, github_pattern),
    ):
        for match in pattern.finditer(text):
            if max_matches is not None and len(matches) >= max_matches:
                raise ValueError("Profile contains too many links")
            matches.append((match.start(), source, match))
    results: dict[tuple[ModSourceType, str, str, str | None, str | None], ParsedModLink] = {}
    for offset, source, match in sorted(matches, key=lambda item: item[0]):
        url = match.group(0)
        fields = match.groupdict()
        start = text.rfind("\n", max(0, offset - 102), offset)
        line = text[start + 1 : offset] + url if start >= 0 or offset <= 102 else ""
        title = titles.get(url) or _extract_title_from_line(line, url)
        domain = fields.get("game", "").lower()
        file_id, community, version = None, None, None
        if source == ModSourceType.NEXUS:
            if filter_game and domain != filter_game.lower().strip():
                continue
            provider_mod_id = fields["mod_id"].lstrip("0")
            if not provider_mod_id or not provider_mod_id.isascii():
                continue
            file_id = _extract_nexus_file_id(url, fields.get("file_id"))
        elif source == ModSourceType.THUNDERSTORE:
            provider_mod_id = f"{fields['namespace']}/{fields['name']}"
            domain = filter_game or ""
            community, version = fields.get("community"), fields.get("version")
            title = title or fields["name"].replace("_", " ")
        else:
            repository = parse_github_repo_url(url)
            if repository is None:
                continue
            provider_mod_id = "/".join(repository)
            domain = filter_game or ""
            version = parse_github_release_tag(url)
        key = (source, domain, provider_mod_id.casefold(), file_id, version)
        existing = results.get(key)
        results[key] = ParsedModLink(
            game_domain=domain,
            source=source,
            provider_mod_id=provider_mod_id,
            file_id=existing.file_id or file_id if existing else file_id,
            title_hint=existing.title_hint or title if existing else title,
            original_url=existing.original_url if existing else url,
            community=existing.community or community if existing else community,
            version=existing.version or version if existing else version,
        )
    return list(results.values())
