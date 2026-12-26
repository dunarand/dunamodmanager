#!/usr/bin/env python3
"""Check a PR's changed paths using explicit revisions and NUL-delimited Git output."""

from __future__ import annotations

import argparse
import os
import subprocess
import sys

PROTECTED_DIRS = (
    ".agents",
    ".agent",
    ".claude",
    ".codex",
    ".gemini",
    ".cursor",
    ".windsurf",
    ".cline",
    ".roo",
    ".kiro",
    "src/dunamodmanager/gui/dependency_graph/graph_assets",
    ".github/workflows",
)
PROTECTED_FILES = {
    "LICENSE",
    "GEMINI.md",
    "CLAUDE.md",
    "CLAUDE.local.md",
    "CODEX.md",
    ".cursorrules",
    ".windsurfrules",
    ".clinerules",
    ".mcp.json",
    "mcp_config.json",
    "implementation_plan.md",
    "walkthrough.md",
}


def machine_owned(path: str) -> bool:
    """Only alias definitions and developer migration declarations are source files."""
    prefix, separator, suffix = path.partition("/translations/.metadata")
    if not separator or (suffix and not suffix.startswith("/")):
        return False
    if prefix == "src/dunamodmanager":
        return suffix not in {"/aliases.json", "/sync/migrations.json"}
    return prefix.startswith("src/dunamodmanager/configs/plugins/")


def protected_paths(base: str, head: str) -> list[str]:
    """Fail closed if history is unavailable; never split filenames on whitespace."""
    result = subprocess.run(
        ["git", "diff", "--name-only", "--no-renames", "-z", f"{base}...{head}", "--"],
        check=True,
        capture_output=True,
    )
    paths = result.stdout.decode("utf-8", errors="surrogateescape").split("\0")
    return [
        path
        for path in paths
        if path in PROTECTED_FILES
        or (machine_owned(path) and os.environ.get("MACHINE_PR") != "true")
        or any(path == folder or path.startswith(folder + "/") for folder in PROTECTED_DIRS)
    ]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", required=True)
    parser.add_argument("--head", default="HEAD")
    args = parser.parse_args()
    try:
        paths = protected_paths(args.base, args.head)
    except (OSError, subprocess.CalledProcessError) as error:
        print(
            f"Cannot inspect protected paths: {error}; fetch base/head history first.",
            file=sys.stderr,
        )
        return 2
    for path in paths:
        print(f"Protected path requires maintainer coordination: {path!r}", file=sys.stderr)
    return int(bool(paths))


if __name__ == "__main__":
    raise SystemExit(main())
