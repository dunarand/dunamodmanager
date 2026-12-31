"""Fetch and parse GitHub Discussions and Issues feeding the compatibility matrix."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from .models import (
    COMPAT_DISCUSSION_CATEGORY_SLUG,
    COMPAT_MAINTAINER_LABEL,
    COMPAT_VERIFIED_LABEL,
    GAME_PLUGIN_LABEL,
    MAINTAINER_ASSOCIATIONS,
    DiscussionReport,
    PluginIssueRef,
    UnmatchedDiscussion,
    normalize_domain_token,
    normalize_runtime,
    normalize_verdict,
)

_API_HEADERS = {
    "Accept": "application/vnd.github+json",
    "X-GitHub-Api-Version": "2022-11-28",
    "User-Agent": "dunamodmanager-compat-matrix",
}

_CHECKED_BOX_RE = re.compile(r"^\s*[-*]\s*\[[xX]\]\s+", re.MULTILINE)
_DOMAIN_SPLIT_RE = re.compile(r"[\s,;]+")

_CATEGORY_QUERY = """
query($owner: String!, $name: String!) {
  repository(owner: $owner, name: $name) {
    discussionCategories(first: 50) {
      nodes {
        id
        slug
      }
    }
  }
}
"""

_DISCUSSIONS_QUERY = """
query($owner: String!, $name: String!, $categoryId: ID!, $cursor: String) {
  repository(owner: $owner, name: $name) {
    discussions(first: 50, after: $cursor, categoryId: $categoryId) {
      pageInfo {
        hasNextPage
        endCursor
      }
      nodes {
        number
        title
        url
        body
        createdAt
        updatedAt
        closed
        authorAssociation
        author {
          login
        }
        labels(first: 20) {
          nodes {
            name
          }
        }
      }
    }
  }
}
"""


@dataclass(frozen=True)
class DiscussionParseBundle:
    """Outcome of parsing all Compatibility Testing GitHub Discussions."""

    reports: tuple[DiscussionReport, ...]
    unmatched: tuple[UnmatchedDiscussion, ...]
    unreviewed_count: int


def parse_markdown_sections(body: str) -> dict[str, str]:
    """Parse GitHub form sections outside fenced code blocks.

    Keeps the first occurrence of each heading and prefers top-level form
    headings (levels 1–3) over deeper subheadings so free-form subsections
    inside ``Test Details`` or ``Details`` never clobber earlier form answers.
    """
    cleaned = re.sub(r"<!--.*?-->", "", body or "", flags=re.DOTALL).strip()
    result: dict[str, str] = {}
    recorded_level: dict[str, int] = {}
    heading: str | None = None
    heading_level = 0
    lines: list[str] = []
    fence: str | None = None

    def _commit() -> None:
        if heading is None:
            return
        content = "\n".join(lines).strip()
        if heading not in result:
            result[heading] = content
            recorded_level[heading] = heading_level
        elif heading_level <= 3 < recorded_level[heading]:
            result[heading] = content
            recorded_level[heading] = heading_level

    for line in cleaned.splitlines():
        marker = re.match(r"^ {0,3}(`{3,}|~{3,})", line)
        if marker:
            token = marker[1]
            if fence is None:
                fence = token
            elif token[0] == fence[0] and len(token) >= len(fence):
                fence = None
        match = re.match(r"^(#{1,6}) (.+?)\s*#*\s*$", line) if fence is None else None
        if match:
            _commit()
            heading_level = len(match[1])
            heading, lines = match[2].strip().casefold(), []
        else:
            lines.append(line)

    _commit()
    return result


def _clean_form_value(raw: str) -> str:
    value = (raw or "").strip()
    if re.sub(r"[\s_*`]+", "", value).casefold() in {"", "noresponse"}:
        return ""
    return value


def _first_section(sections: Mapping[str, str], *names: str) -> str:
    for name in names:
        value = sections.get(name.casefold())
        if value is not None:
            return value
    return ""


def parse_discussions(
    raw_discussions: Sequence[Mapping[str, Any]],
    known_domains: Iterable[str],
) -> DiscussionParseBundle:
    """Filter and parse raw GitHub Discussion payloads into verified reports."""
    valid_domains = frozenset(d.strip().lower() for d in known_domains)
    reports: list[DiscussionReport] = []
    unmatched: list[UnmatchedDiscussion] = []
    unreviewed_count = 0

    for item in raw_discussions:
        raw_labels = item.get("labels")
        if isinstance(raw_labels, Mapping):
            label_nodes = raw_labels.get("nodes") or ()
        elif isinstance(raw_labels, list):
            label_nodes = raw_labels
        else:
            label_nodes = ()

        labels = tuple(
            str(node["name"]).strip()
            for node in label_nodes
            if isinstance(node, Mapping) and node.get("name")
        )
        lowered_labels = {label.casefold() for label in labels}
        if COMPAT_VERIFIED_LABEL not in lowered_labels:
            unreviewed_count += 1
            continue

        number = int(item.get("number") or 0)
        title = str(item.get("title") or "").strip()
        url = str(item.get("url") or "").strip()
        body = str(item.get("body") or "")
        sections = parse_markdown_sections(body)

        test_type = _clean_form_value(_first_section(sections, "Test Type")).casefold()
        if test_type == "distro":
            continue
        if test_type not in {"game", "both"}:
            unmatched.append(
                UnmatchedDiscussion(
                    number=number,
                    title=title,
                    url=url,
                    raw_domain=_clean_form_value(_first_section(sections, "Game Domain")),
                    reason=f"unsupported or missing Test Type ({test_type or 'empty'})",
                )
            )
            continue

        raw_domain = _clean_form_value(_first_section(sections, "Game Domain"))
        domain = normalize_domain_token(raw_domain)
        if not domain or domain not in valid_domains:
            unmatched.append(
                UnmatchedDiscussion(
                    number=number,
                    title=title,
                    url=url,
                    raw_domain=raw_domain,
                    reason="unrecognized or missing Game Domain",
                )
            )
            continue

        author_obj = item.get("author")
        author = (
            str(author_obj.get("login") or "unknown")
            if isinstance(author_obj, Mapping)
            else "unknown"
        )
        association = str(item.get("authorAssociation") or "NONE").strip().upper()
        is_maintainer = (
            association in MAINTAINER_ASSOCIATIONS or COMPAT_MAINTAINER_LABEL in lowered_labels
        )
        tier = "maintainer" if is_maintainer else "community"

        reports.append(
            DiscussionReport(
                number=number,
                title=title,
                url=url,
                domain=domain,
                runtime=normalize_runtime(
                    _clean_form_value(_first_section(sections, "Game Runtime"))
                ),
                dmm_version=_clean_form_value(_first_section(sections, "DMM Version")) or "unknown",
                install_method=_clean_form_value(_first_section(sections, "Installation Method")),
                distro=_clean_form_value(
                    _first_section(sections, "Linux Distribution and Version")
                ),
                game_result=normalize_verdict(_clean_form_value(_first_section(sections, "Game"))),
                tools_result=normalize_verdict(
                    _clean_form_value(_first_section(sections, "Tools"))
                ),
                troubleshooting_result=normalize_verdict(
                    _clean_form_value(_first_section(sections, "Troubleshooting"))
                ),
                tier=tier,
                author=author,
                author_association=association,
                labels=labels,
                created_at=str(item.get("createdAt") or ""),
                updated_at=str(item.get("updatedAt") or item.get("createdAt") or ""),
                closed=bool(item.get("closed", False)),
            )
        )

    return DiscussionParseBundle(
        reports=tuple(reports),
        unmatched=tuple(unmatched),
        unreviewed_count=unreviewed_count,
    )


def parse_open_plugin_issues(
    raw_issues: Sequence[Mapping[str, Any]],
    known_domains: Iterable[str],
) -> tuple[PluginIssueRef, ...]:
    """Parse open ``game-plugin`` issues and attribute them deterministically by domain."""
    valid_domains = frozenset(d.strip().lower() for d in known_domains)
    parsed: list[PluginIssueRef] = []

    for item in raw_issues:
        if "pull_request" in item:
            continue
        state = str(item.get("state") or "open").strip().lower()
        if state != "open":
            continue

        number = int(item.get("number") or 0)
        title = str(item.get("title") or "").strip()
        url = str(item.get("html_url") or item.get("url") or "").strip()
        body = str(item.get("body") or "")
        sections = parse_markdown_sections(body)

        raw_domains = _clean_form_value(
            _first_section(
                sections,
                "Game Domain(s) (optional)",
                "Game Domain(s)",
                "Game Domain",
            )
        )
        multiple_section = _first_section(
            sections,
            "Multiple Configurations (optional)",
            "Multiple Configurations",
        )
        multiple_checked = bool(_CHECKED_BOX_RE.search(multiple_section))

        matched: list[str] = []
        seen: set[str] = set()
        if raw_domains:
            for part in _DOMAIN_SPLIT_RE.split(raw_domains):
                token = normalize_domain_token(part)
                if not token:
                    continue
                if token in {"multiple", "multi", "all"}:
                    multiple_checked = True
                    continue
                if token in valid_domains and token not in seen:
                    matched.append(token)
                    seen.add(token)

        parsed.append(
            PluginIssueRef(
                number=number,
                title=title,
                url=url,
                matched_domains=tuple(matched),
                multiple_configs=multiple_checked or len(matched) > 1,
            )
        )

    parsed.sort(key=lambda issue: issue.number)
    return tuple(parsed)


def github_rest_json(
    url: str,
    *,
    token: str,
    data: Mapping[str, Any] | None = None,
    method: str | None = None,
    opener: Callable[..., Any] = urlopen,
) -> Any:
    """Execute a GitHub REST API request and decode its JSON payload."""
    headers = {
        **_API_HEADERS,
        "Authorization": f"Bearer {token}",
    }
    encoded: bytes | None = None
    if data is not None:
        encoded = json.dumps(data).encode("utf-8")
        headers["Content-Type"] = "application/json"

    req = Request(url, data=encoded, headers=headers, method=method)
    try:
        with opener(req, timeout=30) as response:
            payload = response.read()
            return json.loads(payload.decode("utf-8")) if payload else None
    except HTTPError as err:
        detail = ""
        try:
            err_body = err.read().decode("utf-8", errors="replace").strip()
            parsed = json.loads(err_body) if err_body else {}
            if isinstance(parsed, Mapping) and parsed.get("message"):
                detail = str(parsed["message"])
            elif err_body:
                detail = err_body[:240]
        except OSError, ValueError:
            detail = str(err.reason)
        raise RuntimeError(
            f"GitHub API request {method or 'GET'} {url} failed with HTTP {err.code}: "
            f"{detail or err.reason}"
        ) from err


def github_graphql(
    query: str,
    variables: Mapping[str, Any],
    *,
    token: str,
    api_base: str = "https://api.github.com",
    opener: Callable[..., Any] = urlopen,
) -> dict[str, Any]:
    """Execute a GitHub GraphQL API query and raise on GraphQL errors."""
    result = github_rest_json(
        f"{api_base.rstrip('/')}/graphql",
        token=token,
        data={"query": query, "variables": dict(variables)},
        method="POST",
        opener=opener,
    )
    if not isinstance(result, dict):
        raise RuntimeError("Unexpected non-object response from GitHub GraphQL API.")
    if result.get("errors"):
        messages = "; ".join(str(err.get("message") or err) for err in result["errors"])
        raise RuntimeError(f"GitHub GraphQL error: {messages}")
    data = result.get("data")
    if not isinstance(data, dict):
        raise RuntimeError("GitHub GraphQL response missing 'data' payload.")
    return data


def fetch_compatibility_discussions(
    repo: str,
    *,
    token: str,
    category_slug: str = COMPAT_DISCUSSION_CATEGORY_SLUG,
    api_base: str = "https://api.github.com",
    opener: Callable[..., Any] = urlopen,
) -> list[dict[str, Any]]:
    """Fetch all discussions in the Compatibility Testing category via GraphQL pagination."""
    owner, name = _split_repo(repo)
    cat_data = github_graphql(
        _CATEGORY_QUERY,
        {"owner": owner, "name": name},
        token=token,
        api_base=api_base,
        opener=opener,
    )
    categories = ((cat_data.get("repository") or {}).get("discussionCategories") or {}).get(
        "nodes"
    ) or []
    category_id = next(
        (
            str(node["id"])
            for node in categories
            if isinstance(node, Mapping) and str(node.get("slug") or "") == category_slug
        ),
        None,
    )
    if category_id is None:
        return []

    discussions: list[dict[str, Any]] = []
    cursor: str | None = None
    while True:
        page_data = github_graphql(
            _DISCUSSIONS_QUERY,
            {"owner": owner, "name": name, "categoryId": category_id, "cursor": cursor},
            token=token,
            api_base=api_base,
            opener=opener,
        )
        conn = (page_data.get("repository") or {}).get("discussions") or {}
        nodes = conn.get("nodes") or []
        discussions.extend(node for node in nodes if isinstance(node, dict))
        page_info = conn.get("pageInfo") or {}
        if not page_info.get("hasNextPage"):
            break
        cursor = page_info.get("endCursor")
        if not cursor:
            break

    return discussions


def fetch_open_plugin_issues(
    repo: str,
    *,
    token: str,
    label: str = GAME_PLUGIN_LABEL,
    api_base: str = "https://api.github.com",
    opener: Callable[..., Any] = urlopen,
) -> list[dict[str, Any]]:
    """Fetch all open issues carrying the ``game-plugin`` label via REST pagination."""
    _split_repo(repo)
    issues: list[dict[str, Any]] = []
    page = 1
    while True:
        params = urlencode({"state": "open", "labels": label, "per_page": 100, "page": page})
        url = f"{api_base.rstrip('/')}/repos/{repo}/issues?{params}"
        batch = github_rest_json(url, token=token, opener=opener)
        if not isinstance(batch, list):
            raise RuntimeError(f"Expected list from issues endpoint, got {type(batch).__name__}")
        issues.extend(
            item for item in batch if isinstance(item, dict) and "pull_request" not in item
        )
        if len(batch) < 100:
            break
        page += 1
    return issues


def _split_repo(repo: str) -> tuple[str, str]:
    parts = repo.strip().split("/")
    if len(parts) != 2 or not parts[0] or not parts[1]:
        raise ValueError(f"Invalid repository slug {repo!r}; expected 'owner/repo'.")
    return parts[0], parts[1]
