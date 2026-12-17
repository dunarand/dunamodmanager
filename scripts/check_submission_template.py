"""Validate issue/PR bodies using trusted templates, with optional GitHub feedback."""

from __future__ import annotations

import argparse
import json
import os
import re
from pathlib import Path
from urllib.request import Request, urlopen

import yaml

ROOT = Path(__file__).resolve().parents[1]
MARKER = "<!-- dmm-issue-template-check -->"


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
        match = re.match(r"^#{2,3} (.+?)\s*#*\s*$", line) if fence is None else None
        if match:
            if heading is not None:
                result[heading] = "\n".join(lines).strip()
            heading, lines = match[1], []
        else:
            lines.append(line)
    if heading is not None:
        result[heading] = "\n".join(lines).strip()
    return result


def meaningful(answer: str) -> bool:
    text = re.sub(r"[\s_*`>#-]", "", clean(answer)).casefold()
    return bool(text) and text not in {"noresponse", "n/a", "na", "todo", "tbd"}


def checkboxes(body: str) -> dict[str, bool]:
    """Join wrapped checklist labels before matching their trusted template text."""
    result: dict[str, bool] = {}
    body = re.sub(r"(?ms)^ {0,3}(`{3,}|~{3,}).*?^ {0,3}\1[ \t]*$", "", clean(body))
    pattern = r"(?m)^\s*- \[([ xX])\] (.*(?:\n(?!\s*- \[|\s*$|#)[ \t]+[^\n]+)*)"
    for match in re.finditer(pattern, body):
        label = " ".join(match[2].split())
        result[label] = match[1].casefold() == "x"
    return result


def issue_errors(body: str, root: Path = ROOT) -> list[str]:
    answers = sections(body)
    forms = []
    for path in sorted((root / ".github/ISSUE_TEMPLATE").glob("*.yml")):
        form = yaml.safe_load(path.read_text())
        if "body" in form:
            labels = {field["attributes"]["label"] for field in form["body"] if "id" in field}
            forms.append((len(labels & answers.keys()), form))
    score = max((score for score, _ in forms), default=0)
    candidates = [form for count, form in forms if count == score]
    if not score or len(candidates) != 1:
        return ["Use one of the issue forms at /issues/new/choose; keep its field headings."]
    errors = []
    for field in candidates[0]["body"]:
        if field["type"] == "markdown":
            continue
        attributes = field["attributes"]
        label = attributes["label"]
        answer = answers.get(label, "")
        if field["type"] == "checkboxes":
            checked = checkboxes(answer)
            for option in attributes["options"]:
                if option.get("required") and not checked.get(option["label"]):
                    errors.append(f"Complete the required check in {label}: {option['label']}")
        elif field.get("validations", {}).get("required"):
            if not meaningful(answer):
                errors.append(f"Fill in the required field: {label}.")
            elif field["type"] == "dropdown" and answer not in attributes["options"]:
                errors.append(f"Choose a listed option for: {label}.")
    return errors


def pr_errors(body: str, root: Path = ROOT) -> list[str]:
    answers = sections(body)
    template = sections((root / ".github/pull_request_template.md").read_text())
    errors = []
    for label in ("Description", "Related Issues"):
        answer = answers.get(label, "")
        if not meaningful(answer) or re.fullmatch(r"[-\s]*(?:Fixes|Closes)\s*#\s*", answer):
            errors.append(
                f"Fill in {label}"
                + (" (links or an explicit None)." if label == "Related Issues" else ".")
            )
    allowed = checkboxes(template["Type of Change"])
    selected = checkboxes(answers.get("Type of Change", ""))
    if not any(selected.get(label) for label in allowed):
        errors.append("Select at least one listed Type of Change.")
    required = checkboxes(template["Universal (All Pull Requests)"])
    checked = checkboxes(answers.get("Universal (All Pull Requests)", ""))
    for label in required:
        # The AI attestation applies only if AI assistance was used.
        if not label.startswith("If AI coding assistance") and not checked.get(label):
            errors.append(f"Complete the universal check: {label}")
    return errors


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
        return json.load(response)


def report(event: dict, kind: str, errors: list[str]) -> None:
    repo = event["repository"]["full_name"]
    if kind == "pr":
        github_request(
            f"repos/{repo}/statuses/{event['pull_request']['head']['sha']}",
            {
                "state": "failure" if errors else "success",
                "context": "PR template",
                "description": "Complete the PR template; see workflow log."
                if errors
                else "PR template complete.",
                "target_url": f"https://github.com/{repo}/actions/runs/{os.environ['GITHUB_RUN_ID']}",
            },
        )
        return
    route = f"repos/{repo}/issues/{event['issue']['number']}/comments"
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
    message = (
        "Please edit this issue to complete its template:\n\n"
        + "\n".join(f"- {error}" for error in errors)
        + f"\n\n[Choose an issue form](https://github.com/{repo}/issues/new/choose) and copy its fields into this issue. The check runs again when you edit the issue."
        if errors
        else "The issue template is complete. Thank you for updating it."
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
