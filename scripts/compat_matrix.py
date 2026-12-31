#!/usr/bin/env python3
"""Generate and publish the DMM Game Compatibility Matrix.

Usage:
    # Local / CI generation from offline Docker verification JSON:
    python scripts/compat_matrix.py generate \
        --docker-json compat-out/docker-compat.json \
        --output-dir compat-reports

    # Publish a generated matrix JSON to the bot-owned pinned GitHub Issue:
    python scripts/compat_matrix.py publish \
        --matrix-json compat-reports/compat-matrix.json \
        --repo owner/repo \
        --artifact-url https://github.com/owner/repo/actions/runs/1/artifacts/2
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tomllib
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.compat_tools.github_sources import (  # noqa: E402
    fetch_compatibility_discussions,
    fetch_open_plugin_issues,
    parse_discussions,
    parse_open_plugin_issues,
)
from scripts.compat_tools.models import (  # noqa: E402
    BundledPluginInfo,
    CompatibilityMatrix,
    DiscussionReport,
    DockerCheckDetail,
    DockerGameResult,
    GameMatrixRow,
    MatrixSummary,
    PluginIssueRef,
    UnmatchedDiscussion,
    build_compatibility_matrix,
    load_bundled_plugins,
    load_docker_results_file,
)
from scripts.compat_tools.publish import publish_matrix_issue  # noqa: E402
from scripts.compat_tools.render import (  # noqa: E402
    DEFAULT_MAX_ISSUE_CHARS,
    GITHUB_MAX_ISSUE_CHARS,
    render_matrix_html,
    render_matrix_markdown,
    render_matrix_markdown_chunks,
    render_step_summary,
)

DEFAULT_PLUGINS_DIR = REPO_ROOT / "src" / "dunamodmanager" / "configs" / "plugins"


def _default_revision(repo_root: Path) -> str:
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=True,
        )
        return proc.stdout.strip()
    except OSError, subprocess.SubprocessError:
        return "unknown"


def _default_release_label(repo_root: Path) -> str:
    pyproject = repo_root / "pyproject.toml"
    if not pyproject.is_file():
        return "unreleased"
    data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    version = str((data.get("project") or {}).get("version") or "").strip()
    if not version:
        return "unreleased"
    tag = f"v{version}"
    try:
        proc = subprocess.run(
            ["git", "tag", "--points-at", "HEAD"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=True,
        )
        tags = {line.strip() for line in proc.stdout.splitlines() if line.strip()}
        if tag in tags:
            return tag
    except OSError, subprocess.SubprocessError:
        pass
    return f"{tag} (pre-release)"


def _load_json_fixture(path: Path) -> list[dict[str, Any]]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, list):
        raise ValueError(f"Expected a JSON list in {path}")
    return [item for item in raw if isinstance(item, dict)]


def matrix_from_json_dict(
    data: dict[str, Any],
    *,
    artifact_url_override: str | None = None,
) -> CompatibilityMatrix:
    """Reconstruct a ``CompatibilityMatrix`` instance from ``compat-matrix.json``."""
    rows: list[GameMatrixRow] = []
    for item in data.get("games") or ():
        plugin = BundledPluginInfo(
            domain=str(item["domain"]),
            display_name=str(item["display_name"]),
            has_tools_config=bool(item.get("has_tools_config", False)),
            has_troubleshoot_config=bool(item.get("has_troubleshoot_config", False)),
        )
        raw_docker = item.get("docker")
        docker: DockerGameResult | None = None
        if isinstance(raw_docker, dict):
            checks = tuple(
                DockerCheckDetail(
                    name=str(c.get("name") or ""),
                    category=str(c.get("category") or "game"),
                    passed=bool(c.get("passed", False)),
                    details=str(c.get("details") or ""),
                    errors=tuple(str(e) for e in (c.get("errors") or ())),
                    xfail_reason=c.get("xfail_reason"),
                )
                for c in (raw_docker.get("checks") or ())
            )
            docker = DockerGameResult(
                domain=plugin.domain,
                passed=bool(raw_docker.get("passed", False)),
                game_status=str(raw_docker.get("game") or "n/a"),
                tools_status=str(raw_docker.get("tools") or "n/a"),
                troubleshooting_status=str(raw_docker.get("troubleshooting") or "n/a"),
                game_failed_count=int(raw_docker.get("game_failed_count", 0)),
                game_xfail_count=int(raw_docker.get("game_xfail_count", 0)),
                tools_failed_count=int(raw_docker.get("tools_failed_count", 0)),
                troubleshooting_failed_count=int(raw_docker.get("troubleshooting_failed_count", 0)),
                total_checks=int(raw_docker.get("total_checks", len(checks))),
                failed_count=int(raw_docker.get("failed_count", 0)),
                xfail_count=int(raw_docker.get("xfail_count", 0)),
                checks=checks,
            )

        open_issues = tuple(
            PluginIssueRef(
                number=int(i["number"]),
                title=str(i["title"]),
                url=str(i["url"]),
                matched_domains=tuple(str(d) for d in (i.get("matched_domains") or ())),
                multiple_configs=bool(i.get("multiple_configs", False)),
            )
            for i in (item.get("open_issues") or ())
        )

        def _parse_reports(raw_list: Any) -> tuple[DiscussionReport, ...]:
            return tuple(
                DiscussionReport(
                    number=int(r["number"]),
                    title=str(r["title"]),
                    url=str(r["url"]),
                    domain=str(r["domain"]),
                    runtime=str(r["runtime"]),
                    dmm_version=str(r["dmm_version"]),
                    install_method=str(r.get("install_method") or ""),
                    distro=str(r.get("distro") or ""),
                    game_result=str(r["game_result"]),
                    tools_result=str(r["tools_result"]),
                    troubleshooting_result=str(r["troubleshooting_result"]),
                    tier=str(r["tier"]),
                    author=str(r.get("author") or "unknown"),
                    author_association=str(r.get("author_association") or "NONE"),
                    labels=tuple(str(lbl) for lbl in (r.get("labels") or ())),
                    created_at=str(r.get("created_at") or ""),
                    updated_at=str(r.get("updated_at") or ""),
                    closed=bool(r.get("closed", False)),
                )
                for r in (raw_list or ())
            )

        comm_latest = _parse_reports(item.get("community_reports"))
        maint_latest = _parse_reports(item.get("maintainer_reports"))
        comm_all = _parse_reports(item.get("all_community_reports")) or comm_latest
        maint_all = _parse_reports(item.get("all_maintainer_reports")) or maint_latest
        rows.append(
            GameMatrixRow(
                plugin=plugin,
                docker=docker,
                open_issues=open_issues,
                community_latest_by_runtime=comm_latest,
                maintainer_latest_by_runtime=maint_latest,
                all_community_reports=comm_all,
                all_maintainer_reports=maint_all,
            )
        )

    raw_summary = data["summary"]
    summary = MatrixSummary(
        supported_games=int(raw_summary["supported_games"]),
        docker_tested=int(raw_summary["docker_tested"]),
        docker_passed=int(raw_summary["docker_passed"]),
        docker_failed=int(raw_summary["docker_failed"]),
        docker_xfail_games=int(raw_summary["docker_xfail_games"]),
        games_with_open_issues=int(raw_summary["games_with_open_issues"]),
        open_issue_count=int(raw_summary["open_issue_count"]),
        unattributed_issue_count=int(raw_summary["unattributed_issue_count"]),
        community_verified_games=int(raw_summary["community_verified_games"]),
        maintainer_verified_games=int(raw_summary["maintainer_verified_games"]),
        unreviewed_discussion_count=int(raw_summary.get("unreviewed_discussion_count", 0)),
        unmatched_discussion_count=int(raw_summary.get("unmatched_discussion_count", 0)),
    )

    unattributed = tuple(
        PluginIssueRef(
            number=int(i["number"]),
            title=str(i["title"]),
            url=str(i["url"]),
            matched_domains=tuple(str(d) for d in (i.get("matched_domains") or ())),
            multiple_configs=bool(i.get("multiple_configs", False)),
        )
        for i in (data.get("unattributed_open_issues") or ())
    )
    unmatched = tuple(
        UnmatchedDiscussion(
            number=int(d["number"]),
            title=str(d["title"]),
            url=str(d["url"]),
            raw_domain=str(d.get("raw_domain") or ""),
            reason=str(d.get("reason") or ""),
        )
        for d in (data.get("unmatched_discussions") or ())
    )

    return CompatibilityMatrix(
        release_label=str(data["release_label"]),
        revision=str(data["revision"]),
        refreshed_at=str(data["refreshed_at"]),
        repo_url=data.get("repo_url"),
        workflow_run_url=data.get("workflow_run_url"),
        artifact_url=artifact_url_override
        if artifact_url_override is not None
        else data.get("artifact_url"),
        partial_run=bool(data.get("partial_run", False)),
        summary=summary,
        rows=tuple(rows),
        unattributed_open_issues=unattributed,
        unmatched_discussions=unmatched,
        docker_elapsed_s=data.get("docker_elapsed_s"),
    )


def _cmd_generate(args: argparse.Namespace) -> int:
    all_plugins = load_bundled_plugins(args.plugins_dir)
    all_bundled_domains = [p.domain for p in all_plugins]
    if args.games:
        requested = {g.strip().lower() for g in args.games if g.strip()}
        plugins = [p for p in all_plugins if p.domain in requested]
        if not plugins:
            print("No bundled plugins matched --games filter.", file=sys.stderr)
            return 1
    else:
        plugins = all_plugins
    known_domains = [p.domain for p in plugins]

    docker_results = {}
    docker_elapsed_s = None
    if args.docker_json is not None:
        docker_results, docker_elapsed_s = load_docker_results_file(args.docker_json)

    raw_discussions: list[dict[str, Any]] = []
    raw_issues: list[dict[str, Any]] = []

    if args.discussions_json is not None:
        raw_discussions = _load_json_fixture(args.discussions_json)
    elif not args.offline and args.repo:
        token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
        if not token:
            print(
                "GH_TOKEN or GITHUB_TOKEN is required to query GitHub Discussions.", file=sys.stderr
            )
            return 1
        raw_discussions = fetch_compatibility_discussions(args.repo, token=token)

    if args.issues_json is not None:
        raw_issues = _load_json_fixture(args.issues_json)
    elif not args.offline and args.repo:
        token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
        if not token:
            print("GH_TOKEN or GITHUB_TOKEN is required to query GitHub Issues.", file=sys.stderr)
            return 1
        raw_issues = fetch_open_plugin_issues(args.repo, token=token)

    # Always validate domains against all bundled plugins so partial runs do not falsely flag
    # real discussions/issues for other games as unmatched.
    discussion_bundle = parse_discussions(raw_discussions, all_bundled_domains)
    open_issues = parse_open_plugin_issues(raw_issues, all_bundled_domains)

    if args.games:
        allowed = set(known_domains)
        filtered_discussions = tuple(r for r in discussion_bundle.reports if r.domain in allowed)
        filtered_issues = tuple(
            issue for issue in open_issues if any(d in allowed for d in issue.matched_domains)
        )
        unmatched = ()
    else:
        filtered_discussions = discussion_bundle.reports
        filtered_issues = open_issues
        unmatched = discussion_bundle.unmatched

    revision = args.revision or _default_revision(REPO_ROOT)
    release_label = (args.release_label or "").strip() or _default_release_label(REPO_ROOT)
    refreshed_at = args.refreshed_at or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    repo_url = args.repo_url or (
        f"{args.server_url.rstrip('/')}/{args.repo}" if args.repo else None
    )

    matrix = build_compatibility_matrix(
        plugins=plugins,
        docker_results=docker_results,
        discussions=filtered_discussions,
        unmatched_discussions=unmatched,
        unreviewed_discussion_count=discussion_bundle.unreviewed_count,
        open_issues=filtered_issues,
        release_label=release_label,
        revision=revision,
        refreshed_at=refreshed_at,
        repo_url=repo_url,
        workflow_run_url=args.workflow_run_url,
        artifact_url=args.artifact_url,
        partial_run=bool(args.games),
        docker_elapsed_s=docker_elapsed_s,
    )

    out_dir: Path = args.output_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "compat-matrix.json").write_text(
        json.dumps(matrix.to_json_dict(), indent=2) + "\n", encoding="utf-8"
    )
    (out_dir / "compat-matrix.md").write_text(render_matrix_markdown(matrix), encoding="utf-8")
    (out_dir / "compat-matrix.html").write_text(render_matrix_html(matrix), encoding="utf-8")
    (out_dir / "step-summary.md").write_text(render_step_summary(matrix), encoding="utf-8")

    s = matrix.summary
    print(
        f"Generated compatibility matrix for {s.supported_games} games "
        f"(Docker: {s.docker_passed}/{s.docker_tested} passed, {s.docker_failed} failed; "
        f"Issues: {s.open_issue_count}; Community: {s.community_verified_games}; "
        f"Maintainer: {s.maintainer_verified_games}) -> {out_dir}"
    )
    return 0


def _cmd_publish(args: argparse.Namespace) -> int:
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
    if not token:
        print("GH_TOKEN or GITHUB_TOKEN is required to publish the matrix issue.", file=sys.stderr)
        return 1

    raw = json.loads(args.matrix_json.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        print(f"Expected JSON object in {args.matrix_json}", file=sys.stderr)
        return 1

    if not (1_024 <= args.max_issue_chars <= GITHUB_MAX_ISSUE_CHARS):
        print(
            f"--max-issue-chars must be between 1024 and {GITHUB_MAX_ISSUE_CHARS}.",
            file=sys.stderr,
        )
        return 1

    matrix = matrix_from_json_dict(raw, artifact_url_override=args.artifact_url)
    if matrix.partial_run:
        print(
            "Refusing to publish compatibility matrix from a partial (--games) run.",
            file=sys.stderr,
        )
        return 1
    if (
        matrix.summary.supported_games == 0
        or matrix.summary.docker_tested < matrix.summary.supported_games
    ):
        print(
            "Refusing to publish compatibility matrix with incomplete Docker verification "
            f"results ({matrix.summary.docker_tested}/{matrix.summary.supported_games} tested).",
            file=sys.stderr,
        )
        return 1

    body, continuation_comments = render_matrix_markdown_chunks(
        matrix, max_chars=args.max_issue_chars
    )
    try:
        result = publish_matrix_issue(
            args.repo,
            body=body,
            continuation_comments=continuation_comments,
            token=token,
        )
    except Exception:
        if args.summary_out is not None:
            args.summary_out.parent.mkdir(parents=True, exist_ok=True)
            args.summary_out.write_text(
                render_step_summary(matrix, publish_failed=True),
                encoding="utf-8",
            )
        raise

    if args.summary_out is not None:
        args.summary_out.parent.mkdir(parents=True, exist_ok=True)
        args.summary_out.write_text(
            render_step_summary(matrix, published_url=result.issue_url),
            encoding="utf-8",
        )

    action = "Created" if result.created else "Updated"
    print(
        f"{action} pinned compatibility matrix issue #{result.issue_number} "
        f"({result.issue_url}) with {result.continuation_comments_count} continuation comment(s) "
        f"and {result.deleted_comments_count} deleted stale comment(s)."
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="DMM Game Compatibility Matrix generator")
    sub = parser.add_subparsers(dest="command", required=True)

    gen = sub.add_parser("generate", help="Generate Markdown, HTML, and JSON compatibility reports")
    gen.add_argument(
        "--plugins-dir",
        type=Path,
        default=DEFAULT_PLUGINS_DIR,
        help="Path to bundled game plugins directory",
    )
    gen.add_argument(
        "--docker-json",
        type=Path,
        default=None,
        help="Path to JSON output from docker/scenarios/verify_game_configs.py",
    )
    gen.add_argument(
        "--discussions-json",
        type=Path,
        default=None,
        help="Optional local JSON file of raw GitHub Discussions (skips GraphQL fetch)",
    )
    gen.add_argument(
        "--issues-json",
        type=Path,
        default=None,
        help="Optional local JSON file of raw GitHub Issues (skips REST fetch)",
    )
    gen.add_argument(
        "--offline",
        action="store_true",
        help="Skip live GitHub API calls when fixture files are not provided",
    )
    gen.add_argument("--repo", default="", help="GitHub repository slug (owner/repo)")
    gen.add_argument("--server-url", default="https://github.com", help="GitHub server base URL")
    gen.add_argument("--repo-url", default=None, help="Explicit repository web URL")
    gen.add_argument("--release-label", default="", help="Target release label for report header")
    gen.add_argument("--revision", default="", help="Git commit SHA")
    gen.add_argument("--refreshed-at", default="", help="UTC ISO timestamp")
    gen.add_argument("--workflow-run-url", default=None, help="GitHub Actions workflow run URL")
    gen.add_argument("--artifact-url", default=None, help="Artifact download URL")
    gen.add_argument(
        "--games",
        nargs="+",
        default=None,
        help="Optional domain subset (marks output as partial; ineligible for publication)",
    )
    gen.add_argument(
        "--output-dir",
        type=Path,
        default=Path("compat-reports"),
        help="Directory to write compat-matrix.{md,html,json} and step-summary.md",
    )

    pub = sub.add_parser("publish", help="Publish generated matrix to the bot-owned pinned issue")
    pub.add_argument("--matrix-json", type=Path, required=True, help="Path to compat-matrix.json")
    pub.add_argument("--repo", required=True, help="GitHub repository slug (owner/repo)")
    pub.add_argument("--artifact-url", default=None, help="Uploaded report artifact URL")
    pub.add_argument(
        "--max-issue-chars",
        type=int,
        default=DEFAULT_MAX_ISSUE_CHARS,
        help="Maximum characters per GitHub issue body or continuation comment",
    )
    pub.add_argument(
        "--summary-out",
        type=Path,
        default=None,
        help="Optional path to write updated step-summary.md including the published issue URL",
    )

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "generate":
        return _cmd_generate(args)
    if args.command == "publish":
        return _cmd_publish(args)
    return 2


if __name__ == "__main__":
    sys.exit(main())
