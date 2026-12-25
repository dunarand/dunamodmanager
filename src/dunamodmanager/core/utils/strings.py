"""String manipulation, similarity calculations, and normalization utilities."""

import difflib
import re
from urllib.parse import urlsplit

_EXT_REGEX = re.compile(r"\.(zip|7z|rar|tar\.gz|tar\.xz|tar\.bz2|tar)$", re.IGNORECASE)
_VERSION_STRIP_REGEX = re.compile(
    r"(?:[\s\-]+(?:(?:v|ver|version)\.?\s*\d+(?:\.\d+)*[a-z]?|\d+\.\d+(?:\.\d+)*[a-z]?)|(?:[_.]+|(?<=[a-zA-Z]))(?:(?:v|ver|version)\.?\s*\d+\.\d+(?:\.\d+)*[a-z]?|\d+\.\d+(?:\.\d+)*[a-z]?))\b",
    flags=re.IGNORECASE,
)
_BRACKET_TAG_REGEX = re.compile(r"\[.*?\]|\(.*?\)")


def calculate_name_similarity(name1: str | None, name2: str | None) -> float:
    """Calculate token overlap (Jaccard) and sequence similarity between two names."""
    if not name1 or not name2:
        return 0.0
    if name1 == name2:
        return 1.0

    tokens1 = set(re.findall(r"[a-zA-Z0-9]+", name1.lower()))
    tokens2 = set(re.findall(r"[a-zA-Z0-9]+", name2.lower()))
    if not tokens1 or not tokens2:
        return 0.0

    intersection = tokens1 & tokens2
    union = tokens1 | tokens2
    jaccard = len(intersection) / len(union) if union else 0.0

    norm1 = re.sub(r"[^a-zA-Z0-9]", "", name1).lower()
    norm2 = re.sub(r"[^a-zA-Z0-9]", "", name2).lower()
    if norm1 and norm1 == norm2:
        return 1.0

    seq_ratio = difflib.SequenceMatcher(None, norm1, norm2).ratio()
    return max(jaccard, seq_ratio)


def canonicalize_mod_title(title: str | None) -> str:
    """Normalize a mod title by removing extension, brackets, and version tags."""
    if not title:
        return ""
    cleaned = _EXT_REGEX.sub("", title)
    cleaned = _BRACKET_TAG_REGEX.sub(" ", cleaned)
    cleaned = _VERSION_STRIP_REGEX.sub(" ", cleaned)
    return " ".join(cleaned.split()).strip()


def clean_title_for_grouping(text: str | None) -> str:
    """Strip version patterns, extensions, and punctuation for canonical grouping."""
    if not text:
        return ""
    cleaned = _EXT_REGEX.sub("", text)
    cleaned = _VERSION_STRIP_REGEX.sub("", cleaned)
    return re.sub(r"[\s_\-]+", "", cleaned).lower()


def normalize_dependency_name(name: str | None) -> str:
    """
    Normalize dependency or mod name for robust matching.
    Strips file extensions, version patterns, bracket tags, and non-alphanumeric punctuation.
    Preserves exact mod name components (e.g. '0-Engine' -> '0engine', 'ArchiveXL' -> 'archivexl').
    """
    if not name:
        return ""
    canon = canonicalize_mod_title(name)
    return re.sub(r"[^a-zA-Z0-9]+", "", canon).lower()


_NEXUS_MOD_URL_REGEX = re.compile(
    r"^(?:https?://)?(?:www\.|next\.)?nexusmods\.com(?:/[^/?#\s]+)?/mods/(?P<mod_id>\d+)|^/[^/?#\s]+/mods/(?P<mod_id_rel>\d+)",
    re.IGNORECASE,
)

_GITHUB_REPO_URL_REGEX = re.compile(
    r"^(?:https?://)?(?:www\.)?github\.com/(?P<owner>[a-zA-Z0-9](?:[a-zA-Z0-9_\-]*[a-zA-Z0-9])?)/(?P<repo>[a-zA-Z0-9_.\-]+)(?:/.*)?$",
    re.IGNORECASE,
)

_RESERVED_GITHUB_ROOTS: frozenset[str] = frozenset(
    {
        "about",
        "collections",
        "contact",
        "customer-stories",
        "enterprise",
        "events",
        "explore",
        "features",
        "issues",
        "join",
        "login",
        "marketplace",
        "new",
        "notifications",
        "organizations",
        "orgs",
        "pricing",
        "pulls",
        "readme",
        "search",
        "security",
        "settings",
        "Signup",
        "signup",
        "sponsors",
        "team",
        "topics",
        "trending",
        "users",
    }
)

_THUNDERSTORE_COMMUNITY_URL_REGEX = re.compile(
    r"^(?:https?://)?(?:www\.)?thunderstore\.io/c/(?P<community>[a-zA-Z0-9_\-]+)/p/(?P<namespace>[a-zA-Z0-9_\-]+)/(?P<name>[a-zA-Z0-9_\-]+)(?:/(?:v/(?P<version>[^/?#\s]+))?)?(?:/.*)?$",
    re.IGNORECASE,
)

_THUNDERSTORE_SUBDOMAIN_URL_REGEX = re.compile(
    r"^(?:https?://)?(?P<community>[a-zA-Z0-9_\-]+)\.thunderstore\.io/package/(?P<namespace>[a-zA-Z0-9_\-]+)/(?P<name>[a-zA-Z0-9_\-]+)(?:/(?P<version>\d+\.\d+\.\d+[^/?#\s]*))?(?:/.*)?$",
    re.IGNORECASE,
)

_THUNDERSTORE_DOWNLOAD_URL_REGEX = re.compile(
    r"^(?:https?://)?(?:www\.|gcdn\.|ccdn\.)?thunderstore\.io/package/download/(?P<namespace>[a-zA-Z0-9_\-]+)/(?P<name>[a-zA-Z0-9_\-]+)/(?P<version>[^/?#\s]+)(?:/.*)?$",
    re.IGNORECASE,
)

_THUNDERSTORE_GLOBAL_PACKAGE_URL_REGEX = re.compile(
    r"^(?:https?://)?(?:www\.)?thunderstore\.io/package/(?P<namespace>[a-zA-Z0-9_\-]+)/(?P<name>[a-zA-Z0-9_\-]+)(?:/(?P<version>\d+\.\d+\.\d+[^/?#\s]*))?(?:/.*)?$",
    re.IGNORECASE,
)

ROR2MM_URI_PREFIX_PATTERN = (
    r"ror2mm://v1/install/thunderstore\.io/(?P<namespace>[a-zA-Z0-9_\-]+)/(?P<name>[a-zA-Z0-9_\-]+)"
)

_THUNDERSTORE_ROR2MM_URI_REGEX = re.compile(
    rf"^{ROR2MM_URI_PREFIX_PATTERN}/(?P<version>[^/?#\s]+)(?:/.*)?$",
    re.IGNORECASE,
)

_THUNDERSTORE_VERSIONED_HYPHEN_REGEX = re.compile(
    r"^(?P<namespace>[a-zA-Z0-9_]+)-(?P<name>[a-zA-Z0-9_]+)-(?P<version>\d+\.\d+\.\d+[a-zA-Z0-9._\-]*?)(?:\.zip)?$"
)

_THUNDERSTORE_SLASH_SLUG_REGEX = re.compile(
    r"^(?P<namespace>[a-zA-Z0-9_]+)/(?P<name>[a-zA-Z0-9_]+)(?:/(?P<version>\d+\.\d+\.\d+[a-zA-Z0-9._\-]*))?$"
)

_RESERVED_THUNDERSTORE_SUBDOMAINS: frozenset[str] = frozenset({"www", "gcdn", "ccdn", "api"})


def extract_nexus_mod_id_from_url(url: str | None) -> str | None:
    """Extract numeric Nexus mod ID from a Nexus Mods URL or relative mod path.

    Returns the numeric mod ID string if found and > 0, otherwise None.
    """
    if not url:
        return None
    match = _NEXUS_MOD_URL_REGEX.search(url.strip())
    if match:
        mod_id = match.group("mod_id") or match.group("mod_id_rel")
        if mod_id and mod_id.isdigit() and int(mod_id) > 0:
            return mod_id
    return None


def parse_github_repo_url(url: str | None) -> tuple[str, str] | None:
    """Extract (owner, repo) from a GitHub repository or release URL.

    Returns a (owner, repo) tuple if valid, otherwise None.
    """
    if not url:
        return None
    cleaned = url.strip().split("?", 1)[0].split("#", 1)[0].rstrip("/")
    match = _GITHUB_REPO_URL_REGEX.match(cleaned)
    if not match:
        return None
    owner = match.group("owner").strip()
    repo = match.group("repo").strip()
    if repo.lower().endswith(".git"):
        repo = repo[:-4]
    if not owner or not repo or owner.lower() in _RESERVED_GITHUB_ROOTS:
        return None
    if repo in (".", ".."):
        return None
    return owner, repo


def parse_github_release_tag(url: str | None) -> str | None:
    """Extract a release tag from a GitHub release URL if present.

    Returns the tag name (e.g. 'v1.2.0') or None.
    """
    if not url:
        return None
    cleaned = url.strip().split("?", 1)[0].split("#", 1)[0].rstrip("/")
    match = re.search(r"/releases/tag/([^/?#]+)", cleaned)
    return match.group(1).strip() if match else None


def parse_thunderstore_package_url(
    url_or_slug: str | None,
) -> tuple[str | None, str, str, str | None] | None:
    """Parse a Thunderstore web URL, CDN download URL, ror2mm:// URI, or package slug.

    Returns (community, namespace, name, version) if valid, otherwise None.
    """
    if not url_or_slug:
        return None
    cleaned = url_or_slug.strip().split("?", 1)[0].split("#", 1)[0].rstrip("/")
    if not cleaned:
        return None

    # 1. ror2mm://v1/install/thunderstore.io/{namespace}/{name}/{version}/
    m = _THUNDERSTORE_ROR2MM_URI_REGEX.match(cleaned)
    if m:
        return (
            None,
            m.group("namespace").strip(),
            m.group("name").strip(),
            m.group("version").strip() or None,
        )

    # 2. Direct CDN download URL: https://thunderstore.io/package/download/{ns}/{name}/{ver}/
    m = _THUNDERSTORE_DOWNLOAD_URL_REGEX.match(cleaned)
    if m:
        return (
            None,
            m.group("namespace").strip(),
            m.group("name").strip(),
            m.group("version").strip() or None,
        )

    # 3. Modern community web URL: https://thunderstore.io/c/{community}/p/{ns}/{name}/
    m = _THUNDERSTORE_COMMUNITY_URL_REGEX.match(cleaned)
    if m:
        ver = m.group("version")
        return (
            m.group("community").strip().lower(),
            m.group("namespace").strip(),
            m.group("name").strip(),
            ver.strip() if ver else None,
        )

    # 4. Legacy subdomain web URL: https://{community}.thunderstore.io/package/{ns}/{name}/
    m = _THUNDERSTORE_SUBDOMAIN_URL_REGEX.match(cleaned)
    if m:
        sub = m.group("community").strip().lower()
        if sub not in _RESERVED_THUNDERSTORE_SUBDOMAINS:
            ns = m.group("namespace").strip()
            name = m.group("name").strip()
            if ns.lower() != "download":
                ver = m.group("version")
                return (
                    sub,
                    ns,
                    name,
                    ver.strip() if ver else None,
                )

    # 5. Global package URL: https://thunderstore.io/package/{ns}/{name}/
    m = _THUNDERSTORE_GLOBAL_PACKAGE_URL_REGEX.match(cleaned)
    if m:
        ns = m.group("namespace").strip()
        name = m.group("name").strip()
        if ns.lower() not in ("download", "api"):
            ver = m.group("version")
            return (
                None,
                ns,
                name,
                ver.strip() if ver else None,
            )

    # 6. Versioned dependency string or archive filename: {namespace}-{name}-{version}[.zip]
    if "://" not in cleaned and "/" not in cleaned:
        m = _THUNDERSTORE_VERSIONED_HYPHEN_REGEX.match(cleaned)
        if m:
            return (
                None,
                m.group("namespace").strip(),
                m.group("name").strip(),
                m.group("version").strip(),
            )

    # 7. Shorthand namespace/name[/version] slug
    if "://" not in cleaned and "." not in cleaned.split("/")[0]:
        m = _THUNDERSTORE_SLASH_SLUG_REGEX.match(cleaned)
        if m:
            ns = m.group("namespace").strip()
            name = m.group("name").strip()
            ver = m.group("version")
            if ns.lower() not in _RESERVED_GITHUB_ROOTS:
                return (
                    None,
                    ns,
                    name,
                    ver.strip() if ver else None,
                )

    return None


_DNS_HOSTNAME_REGEX = re.compile(
    r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*$"
)
_URL_CONTROL_OR_SPACE_REGEX = re.compile(r"[\x00-\x1f\x7f\s]")


def is_thunderstore_url(url: str | None) -> bool:
    """Return True when *url* targets a thunderstore.io host or ror2mm install URI."""
    if not isinstance(url, str):
        return False
    cleaned = url.strip()
    if not cleaned or _URL_CONTROL_OR_SPACE_REGEX.search(cleaned):
        return False
    try:
        parts = urlsplit(cleaned)
        _ = parts.port
    except ValueError:
        return False
    scheme = parts.scheme.lower()
    if scheme == "ror2mm":
        return parse_thunderstore_package_url(cleaned) is not None
    if scheme not in {"http", "https"} or parts.username is not None or parts.password is not None:
        return False
    host = (parts.hostname or "").lower()
    if not _DNS_HOSTNAME_REGEX.fullmatch(host):
        return False
    return host == "thunderstore.io" or host.endswith(".thunderstore.io")


def generate_external_requirement_id(
    name: str | None, url: str | None = None, index: int = 1
) -> str:
    """Generate a clean, deterministic unique identifier for an off-site requirement."""
    slug = re.sub(r"[^a-zA-Z0-9]+", "_", (name or "").strip().lower()).strip("_")
    if slug:
        sub = slug[:50].rstrip("_")
        return f"ext_{sub}"
    if url:
        clean_url = re.sub(r"^https?://(?:www\.)?", "", url.strip().lower())
        url_slug = re.sub(r"[^a-zA-Z0-9]+", "_", clean_url).strip("_")
        if url_slug:
            sub = url_slug[:50].rstrip("_")
            return f"ext_{sub}"
    return f"ext_req_{index}"


def extract_mod_uid_from_staging_dir_name(dir_name: str | None) -> str:
    """Read only a canonical UUID suffix from a staging directory name."""
    from dunamodmanager.core.models.mod_identity import normalize_mod_uid

    candidate = (dir_name or "").rsplit("_", 1)[-1]
    try:
        return normalize_mod_uid(candidate)
    except ValueError:
        return ""
