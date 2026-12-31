#!/usr/bin/env python3
"""Classify changed repository paths into safe, fail-closed CI validation lanes.

Usage:
    python scripts/ci_changes.py --event pull_request --base <sha> --head <sha>
    python scripts/ci_changes.py --event push --before <sha> --head <sha>
    python scripts/ci_changes.py --event workflow_call

Every changed path must match an explicit, audited rule to stay in a narrow lane.
Any unrecognized path, empty diff, force-push / unavailable history, or release
``workflow_call`` forces ``full=true`` (fail-closed).
"""

from __future__ import annotations

import argparse
import json
import subprocess
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path

ZERO_SHA = "0" * 40

# Exact files that never affect application runtime, pytest tests/, or static
# Python/packaging checks run by ci.yml (though some are guarded by
# check_protected_paths.py on PRs or by qa-tools.yml / markdown.yml).
NO_CI_EXACT_PATHS: frozenset[str] = frozenset(
    {
        "AGENTS.md",
        "CHANGELOG.md",
        "CODE_OF_CONDUCT.md",
        "CONTRIBUTING.md",
        "LICENSE",
        "README.md",
        "SECURITY.md",
        "THIRD_PARTY_LICENSES.md",
        ".dockerignore",
        "docs/README.md",
        "docs/game_launch_hooks.md",
        "docs/assets/dunamodmanager.png",
        "Justfile",
        ".github/CODEOWNERS",
        ".github/dependabot.yml",
        ".github/pull_request_template.md",
    }
)

# Directory prefixes whose contents are either pure documentation/brand assets
# or explicitly excluded from ci.yml and owned by dedicated workflows
# (docker.yml, qa-tools.yml, markdown.yml, wiki-sync.yml).
NO_CI_PREFIXES: tuple[str, ...] = (
    "docs/assets/",
    "docs/wiki/images/",
    ".github/ISSUE_TEMPLATE/",
    ".github/DISCUSSION_TEMPLATE/",
    "packaging/",
    "docker/",
    "tests/docker/",
    "scripts/tests/",
)

# Files under docs/wiki/ whose structure is verified by
# tests/core/services/test_wiki_docs_service.py in addition to sync_wiki.py.
WIKI_SERVICE_PATHS: frozenset[str] = frozenset(
    {
        "docs/wiki/Home.md",
        "docs/wiki/_Sidebar.md",
    }
)

PACKAGING_EXACT_PATHS: frozenset[str] = frozenset(
    {
        "install.sh",
        "uninstall.sh",
    }
)


@dataclass(frozen=True)
class ChangePlan:
    """Boolean lane routing decisions emitted to GITHUB_OUTPUT."""

    full: bool
    plugins: bool
    i18n: bool
    packaging: bool
    wiki: bool
    wiki_service: bool
    reason: str
    changed_count: int = 0
    i18n_base_ref: str = ""
    include_py315: bool = True

    @property
    def python_matrix(self) -> str:
        """Return compact JSON for the CI quality Python test matrix."""
        entries: list[dict[str, str | bool]] = [
            {"python-version": "3.14", "qa-profile": "tests", "run-coverage": True},
        ]
        if self.include_py315:
            entries.append({"python-version": "3.15", "qa-profile": "tests", "run-coverage": False})
        return json.dumps(entries, separators=(",", ":"))

    @property
    def run_i18n(self) -> bool:
        """Run standalone i18n job only when neither full CI nor plugins covers it."""
        return self.i18n and not self.full and not self.plugins

    @property
    def run_packaging(self) -> bool:
        """Run standalone packaging job only when full CI does not already run it."""
        return self.packaging and not self.full

    @property
    def run_scoped(self) -> bool:
        """Run scoped Python QA job when plugins or wiki-service checks are needed without full CI."""
        return (self.plugins or self.wiki_service) and not self.full

    @property
    def run_wiki(self) -> bool:
        """Run standalone wiki link verification whenever docs/wiki Markdown changes."""
        return self.wiki and not self.run_scoped

    def to_outputs(self) -> dict[str, str]:
        return {
            "full": str(self.full).lower(),
            "plugins": str(self.plugins).lower(),
            "i18n": str(self.i18n).lower(),
            "packaging": str(self.packaging).lower(),
            "wiki": str(self.wiki).lower(),
            "wiki_service": str(self.wiki_service).lower(),
            "run_i18n": str(self.run_i18n).lower(),
            "run_packaging": str(self.run_packaging).lower(),
            "run_scoped": str(self.run_scoped).lower(),
            "run_wiki": str(self.run_wiki).lower(),
            "reason": self.reason,
            "changed_count": str(self.changed_count),
            "i18n_base_ref": self.i18n_base_ref,
            "python_matrix": self.python_matrix,
        }


def _normalize_path(raw: str) -> str:
    path = raw.strip().replace("\\", "/")
    while path.startswith("./"):
        path = path[2:]
    return path


def _classify_single_path(path: str) -> str:
    """Return one lane token: 'none', 'wiki', 'wiki_service', 'i18n', 'plugins', 'packaging', or 'full'."""
    if not path:
        return "full"
    if path in NO_CI_EXACT_PATHS:
        return "none"
    if (
        path.startswith(".github/workflows/")
        and path.endswith((".yml", ".yaml"))
        and path != ".github/workflows/ci.yml"
    ):
        return "none"
    if any(path.startswith(prefix) for prefix in NO_CI_PREFIXES):
        return "none"
    if fnmatchcase(path, "scripts/docker_*.py"):
        return "none"
    if path in WIKI_SERVICE_PATHS or path.startswith("docs/wiki/locales/"):
        return "wiki_service"
    if (
        path == "docs/terminology.yaml"
        or path.startswith("docs/terminology/")
        or (path.startswith("docs/wiki/") and path.endswith(".md"))
    ):
        return "wiki"
    if path.startswith("docs/examples/"):
        return "none" if path.endswith(".md") else "plugins"
    if path.startswith("src/dunamodmanager/translations/"):
        return "i18n"
    if path.startswith("src/dunamodmanager/configs/plugins/"):
        return "plugins"
    if path in PACKAGING_EXACT_PATHS or path.startswith("share/"):
        return "packaging"
    return "full"


def classify_paths(paths: list[str]) -> ChangePlan:
    """Classify a list of changed repository-relative paths fail-closed."""
    normalized = [_normalize_path(item) for item in paths if item.strip()]
    if not normalized:
        return ChangePlan(
            full=True,
            plugins=False,
            i18n=False,
            packaging=False,
            wiki=False,
            wiki_service=False,
            reason="no changed paths reported; failing closed to full CI",
            changed_count=0,
        )

    full = False
    plugins = False
    i18n = False
    packaging = False
    wiki = False
    wiki_service = False
    full_triggers: list[str] = []

    for path in normalized:
        bucket = _classify_single_path(path)
        if bucket == "none":
            continue
        if bucket == "wiki":
            wiki = True
        elif bucket == "wiki_service":
            wiki = True
            wiki_service = True
        elif bucket == "i18n":
            i18n = True
        elif bucket == "plugins":
            plugins = True
        elif bucket == "packaging":
            packaging = True
        else:
            full = True
            full_triggers.append(path)

    if full:
        sample = ", ".join(full_triggers[:3])
        if len(full_triggers) > 3:
            sample += f", ... (+{len(full_triggers) - 3} more)"
        reason = f"full CI required ({sample})"
    else:
        active = [
            name
            for name, enabled in (
                ("plugins", plugins),
                ("i18n", i18n),
                ("packaging", packaging),
                ("wiki_service", wiki_service),
                ("wiki", wiki and not wiki_service),
            )
            if enabled
        ]
        reason = (
            "scoped CI lanes: " + ", ".join(active)
            if active
            else "docs/assets/non-app changes only; skipping heavy CI"
        )

    return ChangePlan(
        full=full,
        plugins=plugins,
        i18n=i18n,
        packaging=packaging,
        wiki=wiki,
        wiki_service=wiki_service,
        reason=reason,
        changed_count=len(normalized),
    )


def git_changed_paths(
    event: str, *, base: str, before: str, head: str, cwd: Path | None = None
) -> tuple[list[str] | None, str | None]:
    """Return (paths, fallback_reason). When fallback_reason is set, caller must fail closed."""
    if event in {"workflow_call", "workflow_dispatch"}:
        return None, f"event {event!r} always requires full CI"

    if event == "pull_request":
        if not base or not head:
            return None, "missing pull_request base/head revisions; failing closed to full CI"
        diff_range = f"{base}...{head}"
    elif event == "push":
        if not before or before == ZERO_SHA or not head:
            return None, "initial branch push or missing before revision; failing closed to full CI"
        diff_range = f"{before}..{head}"
    else:
        return None, f"unhandled event {event!r}; failing closed to full CI"

    try:
        result = subprocess.run(
            ["git", "diff", "--name-only", "--no-renames", "-z", diff_range, "--"],
            cwd=cwd,
            check=True,
            capture_output=True,
        )
    except (OSError, subprocess.CalledProcessError) as error:
        return None, f"git diff unavailable ({error}); failing closed to full CI"

    raw = result.stdout.decode("utf-8", errors="surrogateescape")
    paths = [entry for entry in raw.split("\0") if entry]
    return paths, None


def _is_commit(rev: str, *, cwd: Path | None = None) -> bool:
    """Return True if ``rev`` resolves to a reachable commit object in the checkout."""
    if not rev or rev == ZERO_SHA or rev.startswith("-"):
        return False
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}"],
            cwd=cwd,
            capture_output=True,
            check=False,
        )
    except OSError:
        return False
    return result.returncode == 0


def resolve_i18n_base_ref(
    event: str,
    *,
    base: str = "",
    before: str = "",
    head: str = "HEAD",
    ref: str = "",
    cwd: Path | None = None,
) -> str:
    """Return a reachable commit SHA for projected translation contract checks."""
    if event == "pull_request" and _is_commit(base, cwd=cwd):
        return base
    if event == "push" and not ref.startswith("refs/tags/") and _is_commit(before, cwd=cwd):
        return before
    return head


def compute_plan(
    event: str,
    *,
    base: str = "",
    before: str = "",
    head: str = "HEAD",
    ref: str = "",
    explicit_paths: list[str] | None = None,
    cwd: Path | None = None,
) -> ChangePlan:
    """Compute a fail-closed ChangePlan for a GitHub Actions event."""
    i18n_base_ref = resolve_i18n_base_ref(
        event, base=base, before=before, head=head, ref=ref, cwd=cwd
    )
    include_py315 = event != "pull_request"
    if event in {"workflow_call", "workflow_dispatch"}:
        return ChangePlan(
            full=True,
            plugins=False,
            i18n=False,
            packaging=False,
            wiki=False,
            wiki_service=False,
            reason=f"event {event!r} always requires full CI",
            changed_count=0,
            i18n_base_ref=i18n_base_ref,
            include_py315=include_py315,
        )

    if explicit_paths is not None:
        plan = classify_paths(explicit_paths)
        return ChangePlan(
            full=plan.full,
            plugins=plan.plugins,
            i18n=plan.i18n,
            packaging=plan.packaging,
            wiki=plan.wiki,
            wiki_service=plan.wiki_service,
            reason=plan.reason,
            changed_count=plan.changed_count,
            i18n_base_ref=i18n_base_ref,
            include_py315=include_py315,
        )

    paths, fallback_reason = git_changed_paths(event, base=base, before=before, head=head, cwd=cwd)
    if fallback_reason is not None or paths is None:
        return ChangePlan(
            full=True,
            plugins=False,
            i18n=False,
            packaging=False,
            wiki=False,
            wiki_service=False,
            reason=fallback_reason or "git diff unavailable; failing closed to full CI",
            changed_count=0,
            i18n_base_ref=i18n_base_ref,
            include_py315=include_py315,
        )
    plan = classify_paths(paths)
    return ChangePlan(
        full=plan.full,
        plugins=plan.plugins,
        i18n=plan.i18n,
        packaging=plan.packaging,
        wiki=plan.wiki,
        wiki_service=plan.wiki_service,
        reason=plan.reason,
        changed_count=plan.changed_count,
        i18n_base_ref=i18n_base_ref,
        include_py315=include_py315,
    )


def write_github_outputs(path: Path, outputs: dict[str, str]) -> None:
    """Append key=value outputs in GitHub Actions GITHUB_OUTPUT format."""
    with path.open("a", encoding="utf-8") as handle:
        for key, value in outputs.items():
            safe_value = value.replace("\r", " ").replace("\n", " ")
            handle.write(f"{key}={safe_value}\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--event", required=True, help="GitHub Actions event name.")
    parser.add_argument("--base", default="", help="Base SHA for pull_request diffs.")
    parser.add_argument("--before", default="", help="Previous SHA for push diffs.")
    parser.add_argument("--head", default="HEAD", help="Head SHA to compare against.")
    parser.add_argument("--ref", default="", help="GitHub ref name (e.g. refs/heads/main).")
    parser.add_argument(
        "--paths-file",
        type=Path,
        default=None,
        help="Optional file containing newline-separated changed paths (overrides git diff).",
    )
    parser.add_argument(
        "--github-output",
        type=Path,
        default=None,
        help="Optional path to GitHub Actions GITHUB_OUTPUT file.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print outputs as JSON to stdout.",
    )
    args = parser.parse_args(argv)

    explicit_paths: list[str] | None = None
    if args.paths_file is not None:
        explicit_paths = args.paths_file.read_text(encoding="utf-8").splitlines()

    plan = compute_plan(
        args.event,
        base=args.base,
        before=args.before,
        head=args.head,
        ref=args.ref,
        explicit_paths=explicit_paths,
    )
    outputs = plan.to_outputs()

    if args.github_output is not None:
        write_github_outputs(args.github_output, outputs)

    if args.json:
        print(json.dumps(outputs, indent=2, sort_keys=True))
    else:
        print(f"CI routing: {plan.reason} (changed files: {plan.changed_count})")
        for key in ("full", "run_scoped", "run_i18n", "run_packaging", "run_wiki"):
            print(f"  {key}={outputs[key]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
