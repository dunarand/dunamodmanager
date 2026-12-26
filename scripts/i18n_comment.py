"""Publish a trusted link to the read-only impact job, without parsing its artifacts."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

MARKER = "<!-- dmm-i18n-pr-impact -->"


def pages(endpoint: str) -> list[dict[str, Any]]:
    result = subprocess.run(
        ["gh", "api", "--paginate", "--slurp", f"repos/{{owner}}/{{repo}}/{endpoint}"],
        capture_output=True,
        text=True,
        check=True,
    )
    return [item for page in json.loads(result.stdout) for item in page]


def publish(run: dict[str, Any]) -> None:
    source = run.get("head_repository")
    if (
        not source
        or run["event"] != "pull_request"
        or run["conclusion"] not in {"success", "failure"}
    ):
        return
    # Fork runs can have an empty pull_requests array. Require an unambiguous
    # live head repository, branch and SHA in that case as well.
    associated = {pr["number"] for pr in run["pull_requests"]}
    query = urlencode({"head": f"{source['owner']['login']}:{run['head_branch']}", "state": "open"})
    candidates = [
        pr["number"]
        for pr in pages(f"pulls?{query}")
        if (not associated or pr["number"] in associated)
        and (pr["head"]["repo"] or {}).get("id") == source["id"]
        and pr["head"]["ref"] == run["head_branch"]
        and pr["head"]["sha"] == run["head_sha"]
    ]
    if len(candidates) != 1:
        return
    number = candidates[0]
    endpoint = f"issues/{number}/comments"
    for comment in pages(f"{endpoint}?per_page=100"):
        if comment["user"]["login"] == "github-actions[bot]" and (comment["body"] or "").startswith(
            MARKER
        ):
            endpoint = f"issues/comments/{comment['id']}"
            break
    url = f"{os.environ['GITHUB_SERVER_URL']}/{os.environ['GITHUB_REPOSITORY']}/actions/runs/{int(run['id'])}"
    body = f"{MARKER}\nLocalization check **{run['conclusion']}**. [View impact report and validation logs]({url})."
    method = "PATCH" if endpoint.startswith("issues/comments/") else "POST"
    subprocess.run(
        [
            "gh",
            "api",
            "--silent",
            "--method",
            method,
            f"repos/{{owner}}/{{repo}}/{endpoint}",
            "-f",
            f"body={body}",
        ],
        check=True,
    )


if __name__ == "__main__":
    publish(json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())["workflow_run"])
