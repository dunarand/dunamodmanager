"""Publish and maintain the bot-owned pinned Game Compatibility Matrix GitHub Issue."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode
from urllib.request import urlopen

from .github_sources import _split_repo, github_rest_json
from .models import (
    CONTINUATION_MARKER_PREFIX,
    CONTINUATION_MARKER_SUFFIX,
    MATRIX_ISSUE_TITLE,
    MATRIX_MARKER,
)

BOT_LOGIN = "github-actions[bot]"


@dataclass(frozen=True)
class PublishResult:
    """Result of publishing or updating the pinned compatibility matrix issue."""

    issue_number: int
    issue_url: str
    created: bool
    continuation_comments_count: int
    deleted_comments_count: int


def _list_paginated(
    url_base: str,
    *,
    token: str,
    params: dict[str, Any],
    opener: Callable[..., Any] = urlopen,
) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    page = 1
    while True:
        query = urlencode({**params, "per_page": 100, "page": page})
        batch = github_rest_json(f"{url_base}?{query}", token=token, opener=opener)
        if not isinstance(batch, list):
            raise RuntimeError(f"Expected list response from {url_base}")
        items.extend(entry for entry in batch if isinstance(entry, dict))
        if len(batch) < 100:
            break
        page += 1
    return items


def find_bot_matrix_issue(
    repo: str,
    *,
    token: str,
    api_base: str = "https://api.github.com",
    opener: Callable[..., Any] = urlopen,
) -> dict[str, Any] | None:
    """Locate the oldest open ``github-actions[bot]`` issue marked with ``MATRIX_MARKER``."""
    _split_repo(repo)
    issues = _list_paginated(
        f"{api_base.rstrip('/')}/repos/{repo}/issues",
        token=token,
        params={"state": "open", "creator": BOT_LOGIN, "sort": "created", "direction": "asc"},
        opener=opener,
    )
    matches = [
        issue
        for issue in issues
        if "pull_request" not in issue
        and isinstance(issue.get("user"), dict)
        and issue["user"].get("login") == BOT_LOGIN
        and isinstance(issue.get("body"), str)
        and issue["body"].startswith(MATRIX_MARKER)
    ]
    if not matches:
        return None
    matches.sort(key=lambda item: int(item.get("number") or 0))
    return matches[0]


def _is_bot_continuation_comment(comment: dict[str, Any]) -> bool:
    user = comment.get("user")
    login = user.get("login") if isinstance(user, dict) else None
    body = comment.get("body")
    return (
        login == BOT_LOGIN
        and isinstance(body, str)
        and body.startswith(CONTINUATION_MARKER_PREFIX)
        and CONTINUATION_MARKER_SUFFIX in body.splitlines()[0]
    )


def publish_matrix_issue(
    repo: str,
    *,
    body: str,
    continuation_comments: Sequence[str],
    token: str,
    title: str = MATRIX_ISSUE_TITLE,
    api_base: str = "https://api.github.com",
    opener: Callable[..., Any] = urlopen,
) -> PublishResult:
    """Create or update the bot-owned compatibility matrix issue and continuation comments."""
    _split_repo(repo)
    if not body.startswith(MATRIX_MARKER):
        raise ValueError("Matrix issue body must start with the bot ownership marker.")
    for part_body in continuation_comments:
        first_line = part_body.splitlines()[0] if part_body else ""
        if not (
            first_line.startswith(CONTINUATION_MARKER_PREFIX)
            and CONTINUATION_MARKER_SUFFIX in first_line
        ):
            raise ValueError("Continuation comment body must start with a bot continuation marker.")

    base = api_base.rstrip("/")
    existing = find_bot_matrix_issue(repo, token=token, api_base=base, opener=opener)

    if existing is not None:
        issue_number = int(existing["number"])
        updated = github_rest_json(
            f"{base}/repos/{repo}/issues/{issue_number}",
            token=token,
            data={"title": title, "body": body},
            method="PATCH",
            opener=opener,
        )
        issue_url = str((updated or existing).get("html_url") or "")
        created = False
    else:
        created_issue = github_rest_json(
            f"{base}/repos/{repo}/issues",
            token=token,
            data={"title": title, "body": body},
            method="POST",
            opener=opener,
        )
        if not isinstance(created_issue, dict) or not created_issue.get("number"):
            raise RuntimeError("GitHub API did not return an issue number when creating matrix.")
        issue_number = int(created_issue["number"])
        issue_url = str(created_issue.get("html_url") or "")
        created = True

    existing_comments = _list_paginated(
        f"{base}/repos/{repo}/issues/{issue_number}/comments",
        token=token,
        params={},
        opener=opener,
    )
    bot_parts = [c for c in existing_comments if _is_bot_continuation_comment(c)]

    for idx, part_body in enumerate(continuation_comments):
        if idx < len(bot_parts):
            comment_id = int(bot_parts[idx]["id"])
            if bot_parts[idx].get("body") != part_body:
                github_rest_json(
                    f"{base}/repos/{repo}/issues/comments/{comment_id}",
                    token=token,
                    data={"body": part_body},
                    method="PATCH",
                    opener=opener,
                )
        else:
            github_rest_json(
                f"{base}/repos/{repo}/issues/{issue_number}/comments",
                token=token,
                data={"body": part_body},
                method="POST",
                opener=opener,
            )

    deleted = 0
    for stale in bot_parts[len(continuation_comments) :]:
        comment_id = int(stale["id"])
        github_rest_json(
            f"{base}/repos/{repo}/issues/comments/{comment_id}",
            token=token,
            method="DELETE",
            opener=opener,
        )
        deleted += 1

    return PublishResult(
        issue_number=issue_number,
        issue_url=issue_url,
        created=created,
        continuation_comments_count=len(continuation_comments),
        deleted_comments_count=deleted,
    )
