#!/usr/bin/env python3
"""Select full Docker QA or an application image smoke test from event changes."""

from __future__ import annotations

import argparse
from fnmatch import fnmatchcase
from pathlib import Path

from scripts.ci_changes import git_changed_paths, write_github_outputs

FULL_PATHS = (
    "docker/**",
    ".dockerignore",
    "tests/docker/**",
    "pyproject.toml",
    ".python-version",
    "uv.lock",
    "src/dunamodmanager/core/dev/**",
    "scripts/docker_*.py",
    "scripts/ci*_changes.py",
    "scripts/qa.py",
    "scripts/test_display.py",
    "scripts/pytest_*.py",
    "tests/conftest.py",
    "Justfile",
    ".github/workflows/docker.yml",
    ".github/workflows/release.yml",
)


def image_suite(
    event: str,
    *,
    ref: str = "",
    base: str = "",
    before: str = "",
    head: str = "HEAD",
    cwd: Path | None = None,
) -> str:
    """Fail closed to full QA when history is missing or the event is unconditional."""
    if event not in {"push", "pull_request"} or ref.startswith("refs/tags/"):
        return "full"
    paths, error = git_changed_paths(event, base=base, before=before, head=head, cwd=cwd)
    if error or not paths:
        return "full"
    if any(fnmatchcase(path, pattern) for path in paths for pattern in FULL_PATHS):
        return "full"
    application = any(
        path.startswith("src/dunamodmanager/")
        and not path.startswith(
            ("src/dunamodmanager/configs/plugins/", "src/dunamodmanager/translations/")
        )
        for path in paths
    )
    return "smoke" if event == "push" and application else "none"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--event", required=True)
    parser.add_argument("--ref", default="")
    parser.add_argument("--base", default="")
    parser.add_argument("--before", default="")
    parser.add_argument("--head", default="HEAD")
    parser.add_argument("--github-output", type=Path, required=True)
    args = parser.parse_args()
    suite = image_suite(
        args.event, ref=args.ref, base=args.base, before=args.before, head=args.head
    )
    write_github_outputs(args.github_output, {"image_suite": suite})
    print(f"Docker QA image suite: {suite}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
