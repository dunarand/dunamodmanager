"""Check minimal issue/PR answers, with optional GitHub labels and feedback."""

from __future__ import annotations

import argparse
import json
import os
import re
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

MARKER = "<!-- dmm-issue-template-check -->"
NEEDS_INFO = "needs-info"


def clean(body: str) -> str:
    """Comments carry instructions, not contributor answers."""
    return re.sub(r"<!--.*?-->", "", body, flags=re.DOTALL).strip()


def sections(body: str) -> dict[str, str]:
    """Read headings outside fenced code, retaining code as answer content."""
    result: dict[str, str] = {}
    heading = None
    lines: list[str] = []
    fence = None
    for line in clean(body).splitlines():
        marker = re.match(r"^ {0,3}(`{3,}|~{3,})", line)
        if marker:
            token = marker[1]
            if fence is None:
                fence = token
            elif token[0] == fence[0] and len(token) >= len(fence):
                fence = None
        match = re.match(r"^#{1,6} (.+?)\s*#*\s*$", line) if fence is None else None
        if match:
            if heading is not None:
                result[heading] = "\n".join(lines).strip()
            heading, lines = match[1].strip().casefold(), []
        else:
            lines.append(line)
    if heading is not None:
        result[heading] = "\n".join(lines).strip()
    return result


def meaningful(answer: str) -> bool:
    text = re.sub(r"[\s_*`>#-]", "", clean(answer)).casefold()
    return any(char.isalnum() for char in text) and text not in {
        "noresponse",
        "n/a",
        "na",
        "none",
        "todo",
        "tbd",
    }


def required_answers(body: str, fields: dict[str, tuple[str, ...]]) -> list[str]:
    """Require short answers without policing categories or optional metadata."""
    answers = sections(body)
    return [
        f"Fill in {label}: add a short answer under the {label} heading."
        for label, aliases in fields.items()
        if not any(meaningful(answers.get(alias.casefold(), "")) for alias in aliases)
    ]


def issue_errors(body: str) -> list[str]:
    # Accept earlier issue forms too, so existing reports need no migration.
    summary = (
        "Summary",
        "Bug Description",
        "Problem Statement / Motivation",
        "Issue Description / Needed Rule Change",
        "Game Name",
    )
    details = (
        "Details",
        "Steps to Reproduce",
        "Expected vs Actual Behavior",
        "Proposed Solution & Desired Behavior",
        "Nexus Mods URL / Domain Slug",
        "Mod Directory Structure & Deployment Rules",
    )
    return required_answers(body, {"Summary": summary, "Details": details})


def pr_errors(body: str) -> list[str]:
    return required_answers(
        body,
        {
            "Summary": ("Summary", "Description"),
            "Validation": ("Validation", "Testing", "Test plan"),
        },
    )


def github_request(route: str, data: dict | None = None, method: str | None = None):
    request = Request(
        f"https://api.github.com/{route}",
        data=json.dumps(data).encode() if data is not None else None,
        headers={
            "Authorization": f"Bearer {os.environ['GH_TOKEN']}",
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
        method=method,
    )
    with urlopen(request, timeout=30) as response:
        payload = response.read()
        return json.loads(payload) if payload else None


def update_label(repo: str, submission: dict, incomplete: bool) -> None:
    """Own only the template label; preserve all maintainer-assigned labels."""
    labels = {label["name"] for label in submission.get("labels", [])}
    route = f"repos/{repo}/issues/{submission['number']}/labels"
    if incomplete and NEEDS_INFO not in labels:
        label_route = f"repos/{repo}/labels/{NEEDS_INFO}"
        try:
            github_request(label_route)
        except HTTPError as error:
            if error.code != 404:
                raise
            try:
                github_request(
                    f"repos/{repo}/labels",
                    {
                        "name": NEEDS_INFO,
                        "color": "fbca04",
                        "description": "Submission is missing its summary or supporting details.",
                    },
                )
            except HTTPError as error:
                if error.code != 422:
                    raise
                # Another runner may have created the repository label first.
                github_request(label_route)
        github_request(route, {"labels": [NEEDS_INFO]})
    elif not incomplete and NEEDS_INFO in labels:
        try:
            github_request(f"{route}/{NEEDS_INFO}", method="DELETE")
        except HTTPError as error:
            if error.code != 404:
                raise


def report(event: dict, kind: str, errors: list[str]) -> None:
    repo = event["repository"]["full_name"]
    submission = event["issue" if kind == "issue" else "pull_request"]
    update_label(repo, submission, bool(errors))
    if kind == "pr":
        github_request(
            f"repos/{repo}/statuses/{submission['head']['sha']}",
            {
                "state": "failure" if errors else "success",
                "context": "PR template",
                "description": "Add summary and validation notes; see the PR feedback comment."
                if errors
                else "PR template complete.",
                "target_url": f"https://github.com/{repo}/actions/runs/{os.environ['GITHUB_RUN_ID']}",
            },
        )
    route = f"repos/{repo}/issues/{submission['number']}/comments"
    previous = None
    page = 1
    while True:
        comments = github_request(f"{route}?per_page=100&page={page}")
        previous = next(
            (
                comment
                for comment in comments
                if comment["user"]["login"] == "github-actions[bot]" and MARKER in comment["body"]
            ),
            None,
        )
        if previous or len(comments) < 100:
            break
        page += 1
    if not errors and previous is None:
        return
    headings = "Summary and Details" if kind == "issue" else "Summary and Validation"
    message = (
        "A little more information is needed before review:\n\n"
        + "\n".join(f"- {error}" for error in errors)
        + f"\n\nEdit the body to add {headings} headings with short answers. "
        "Technical details you do not know can be left out. "
        "The needs-info label will be removed automatically when these answers are present."
        if errors
        else "The required answers are present; the needs-info label has been cleared. Thank you."
    )
    data = {"body": f"{MARKER}\n{message}"}
    if previous:
        if previous["body"] != data["body"]:
            github_request(f"repos/{repo}/issues/comments/{previous['id']}", data, "PATCH")
    else:
        github_request(route, data)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kind", choices=("issue", "pr"), required=True)
    parser.add_argument("--event", type=Path, required=True)
    parser.add_argument("--report-github", action="store_true")
    args = parser.parse_args()
    event = json.loads(args.event.read_text())
    key = "issue" if args.kind == "issue" else "pull_request"
    # Fetch current metadata so a delayed event cannot overwrite a newer edit's result.
    if args.report_github:
        repo = event["repository"]["full_name"]
        endpoint = "issues" if args.kind == "issue" else "pulls"
        event[key] = github_request(f"repos/{repo}/{endpoint}/{event[key]['number']}")
    validator = issue_errors if args.kind == "issue" else pr_errors
    errors = validator(event[key].get("body") or "")
    if args.report_github:
        report(event, args.kind, errors)
    for error in errors:
        print(error)
    if not errors:
        print("Submission template complete.")
    return int(bool(errors))


if __name__ == "__main__":
    raise SystemExit(main())
