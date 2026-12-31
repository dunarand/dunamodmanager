"""Data models, bundled plugin discovery, and Docker verification result parsing."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import yaml

MATRIX_MARKER = "<!-- dmm-compat-matrix -->"
CONTINUATION_MARKER_PREFIX = "<!-- dmm-compat-matrix-part-"
CONTINUATION_MARKER_SUFFIX = " -->"
MATRIX_ISSUE_TITLE = "Game Compatibility Matrix"

COMPAT_VERIFIED_LABEL = "compat-verified"
COMPAT_MAINTAINER_LABEL = "compat-maintainer"
GAME_PLUGIN_LABEL = "game-plugin"
COMPAT_DISCUSSION_CATEGORY_SLUG = "compatibility-testing"
MAINTAINER_ASSOCIATIONS = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})

_SEMVER_RE = re.compile(
    r"^\s*v?(?P<major>\d+)\.(?P<minor>\d+)\.(?P<patch>\d+)"
    r"(?:-(?P<prerelease>[0-9A-Za-z.-]+))?"
    r"(?:\+(?P<build>[0-9A-Za-z.-]+))?"
    r"(?:\s+\([^)]*\))?\s*$",
    re.IGNORECASE,
)


def parse_version_sort_key(
    version: str,
) -> tuple[int, int, int, int, int, tuple[tuple[int, int | str], ...]]:
    """Return a SemVer 2.0-aware sort key favoring higher semantic release versions.

    Structured releases sort above commit hashes or free-text labels; final
    releases sort above pre-releases with the same numeric version; build
    metadata (``+...``) does not demote a release; numeric pre-release tokens
    compare numerically (``alpha.10`` > ``alpha.2``). Non-semver strings share
    an empty tie-breaker so callers fall back to timestamps chronologically.
    """
    match = _SEMVER_RE.match(version or "")
    if not match:
        return (0, 0, 0, 0, 0, ())
    major = int(match.group("major"))
    minor = int(match.group("minor"))
    patch = int(match.group("patch"))
    prerelease = (match.group("prerelease") or "").strip()
    is_stable = 1 if not prerelease else 0
    pre_parts: list[tuple[int, int | str]] = []
    if prerelease:
        for token in prerelease.split("."):
            if token.isdigit():
                pre_parts.append((0, int(token)))
            else:
                pre_parts.append((1, token.casefold()))
    return (1, major, minor, patch, is_stable, tuple(pre_parts))


def normalize_domain_token(raw: str) -> str:
    """Normalize a domain identifier from free text or Markdown form answers."""
    cleaned = raw.strip().strip("`'\"*_()[].,;")
    return cleaned.strip().lower()


def normalize_runtime(raw: str) -> str:
    """Normalize a Compatibility Testing Discussion runtime answer."""
    lowered = re.sub(r"[\s_*`]+", " ", raw or "").strip().casefold()
    if lowered in {"native linux", "native", "linux"}:
        return "Native Linux"
    if lowered == "proton":
        return "Proton"
    if lowered == "wine":
        return "Wine"
    return "Other"


def normalize_verdict(raw: str) -> str:
    """Normalize a component result answer from a Compatibility Testing Discussion."""
    lowered = re.sub(r"[\s_*`]+", " ", raw or "").strip().casefold()
    if lowered == "pass":
        return "Pass"
    if lowered == "fail":
        return "Fail"
    if lowered in {"not applicable", "n/a", "na"}:
        return "Not applicable"
    return "Not tested"


@dataclass(frozen=True)
class BundledPluginInfo:
    """Static metadata for one bundled non-generic game configuration."""

    domain: str
    display_name: str
    has_tools_config: bool = False
    has_troubleshoot_config: bool = False


@dataclass(frozen=True)
class DockerCheckDetail:
    """Individual check outcome recorded by ``verify_game_configs.py``."""

    name: str
    category: str
    passed: bool
    details: str = ""
    errors: tuple[str, ...] = ()
    xfail_reason: str | None = None

    @property
    def is_xfail(self) -> bool:
        return not self.passed and bool(self.xfail_reason)


@dataclass(frozen=True)
class DockerGameResult:
    """Aggregated offline Docker verification result for one bundled game."""

    domain: str
    passed: bool
    game_status: str
    tools_status: str
    troubleshooting_status: str
    game_failed_count: int = 0
    game_xfail_count: int = 0
    tools_failed_count: int = 0
    troubleshooting_failed_count: int = 0
    total_checks: int = 0
    failed_count: int = 0
    xfail_count: int = 0
    checks: tuple[DockerCheckDetail, ...] = ()


@dataclass(frozen=True)
class DiscussionReport:
    """Parsed, reviewed Compatibility Testing GitHub Discussion report."""

    number: int
    title: str
    url: str
    domain: str
    runtime: str
    dmm_version: str
    install_method: str
    distro: str
    game_result: str
    tools_result: str
    troubleshooting_result: str
    tier: str  # "maintainer" | "community"
    author: str
    author_association: str
    labels: tuple[str, ...]
    created_at: str
    updated_at: str
    closed: bool = False


@dataclass(frozen=True)
class UnmatchedDiscussion:
    """Reviewed discussion whose Game Domain did not match any bundled plugin."""

    number: int
    title: str
    url: str
    raw_domain: str
    reason: str


@dataclass(frozen=True)
class PluginIssueRef:
    """Open ``game-plugin`` issue reference."""

    number: int
    title: str
    url: str
    matched_domains: tuple[str, ...] = ()
    multiple_configs: bool = False


@dataclass(frozen=True)
class GameMatrixRow:
    """Combined compatibility state for one bundled game profile."""

    plugin: BundledPluginInfo
    docker: DockerGameResult | None
    open_issues: tuple[PluginIssueRef, ...] = ()
    community_latest_by_runtime: tuple[DiscussionReport, ...] = ()
    maintainer_latest_by_runtime: tuple[DiscussionReport, ...] = ()
    all_community_reports: tuple[DiscussionReport, ...] = ()
    all_maintainer_reports: tuple[DiscussionReport, ...] = ()


@dataclass(frozen=True)
class MatrixSummary:
    """Top-level aggregate counts for the compatibility matrix."""

    supported_games: int
    docker_tested: int
    docker_passed: int
    docker_failed: int
    docker_xfail_games: int
    games_with_open_issues: int
    open_issue_count: int
    unattributed_issue_count: int
    community_verified_games: int
    maintainer_verified_games: int
    unreviewed_discussion_count: int = 0
    unmatched_discussion_count: int = 0


@dataclass(frozen=True)
class CompatibilityMatrix:
    """Complete compatibility matrix payload ready for Markdown, HTML, and JSON rendering."""

    release_label: str
    revision: str
    refreshed_at: str
    repo_url: str | None
    workflow_run_url: str | None
    artifact_url: str | None
    partial_run: bool
    summary: MatrixSummary
    rows: tuple[GameMatrixRow, ...]
    unattributed_open_issues: tuple[PluginIssueRef, ...] = ()
    unmatched_discussions: tuple[UnmatchedDiscussion, ...] = ()
    docker_elapsed_s: float | None = None

    def to_json_dict(self) -> dict[str, Any]:
        """Serialize the matrix into a stable machine-readable dictionary."""
        return {
            "schema_version": 1,
            "release_label": self.release_label,
            "revision": self.revision,
            "refreshed_at": self.refreshed_at,
            "repo_url": self.repo_url,
            "workflow_run_url": self.workflow_run_url,
            "artifact_url": self.artifact_url,
            "partial_run": self.partial_run,
            "docker_elapsed_s": self.docker_elapsed_s,
            "summary": asdict(self.summary),
            "games": [
                {
                    "domain": row.plugin.domain,
                    "display_name": row.plugin.display_name,
                    "has_tools_config": row.plugin.has_tools_config,
                    "has_troubleshoot_config": row.plugin.has_troubleshoot_config,
                    "docker": _docker_to_dict(row.docker) if row.docker is not None else None,
                    "open_issues": [asdict(issue) for issue in row.open_issues],
                    "community_reports": [asdict(r) for r in row.community_latest_by_runtime],
                    "maintainer_reports": [asdict(r) for r in row.maintainer_latest_by_runtime],
                    "all_community_reports": [asdict(r) for r in row.all_community_reports],
                    "all_maintainer_reports": [asdict(r) for r in row.all_maintainer_reports],
                }
                for row in self.rows
            ],
            "unattributed_open_issues": [asdict(i) for i in self.unattributed_open_issues],
            "unmatched_discussions": [asdict(d) for d in self.unmatched_discussions],
        }


def _docker_to_dict(result: DockerGameResult) -> dict[str, Any]:
    return {
        "passed": result.passed,
        "game": result.game_status,
        "tools": result.tools_status,
        "troubleshooting": result.troubleshooting_status,
        "game_failed_count": result.game_failed_count,
        "game_xfail_count": result.game_xfail_count,
        "tools_failed_count": result.tools_failed_count,
        "troubleshooting_failed_count": result.troubleshooting_failed_count,
        "total_checks": result.total_checks,
        "failed_count": result.failed_count,
        "xfail_count": result.xfail_count,
        "checks": [asdict(c) for c in result.checks],
    }


def load_bundled_plugins(plugins_root: Path) -> list[BundledPluginInfo]:
    """Load all bundled non-generic game plugins directly from the repository tree.

    Reading the repository directory directly avoids picking up local developer
    overrides from ``~/.config/dunamodmanager/plugins/``.
    """
    if not plugins_root.is_dir():
        raise FileNotFoundError(f"Bundled plugins directory not found: {plugins_root}")

    plugins: list[BundledPluginInfo] = []
    for entry in sorted(plugins_root.iterdir()):
        if not entry.is_dir() or entry.name.startswith("_") or entry.name == "generic":
            continue
        game_yaml = entry / "game.yaml"
        if not game_yaml.is_file():
            continue
        raw = yaml.safe_load(game_yaml.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError(f"Invalid game.yaml manifest: {game_yaml}")
        domain = str(raw.get("domain_name") or entry.name).strip().lower()
        display_name = str(raw.get("display_name") or domain).strip()
        plugins.append(
            BundledPluginInfo(
                domain=domain,
                display_name=display_name,
                has_tools_config=(entry / "tools.yaml").is_file(),
                has_troubleshoot_config=(entry / "troubleshoot.yaml").is_file(),
            )
        )

    plugins.sort(key=lambda item: (item.display_name.casefold(), item.domain))
    return plugins


def _classify_category(checks: Sequence[DockerCheckDetail]) -> tuple[str, int, int]:
    """Return ``(status, failed_count, xfail_count)`` for a slice of Docker checks."""
    if not checks:
        return ("n/a", 0, 0)
    failed = sum(1 for c in checks if not c.passed and not c.is_xfail)
    xfail = sum(1 for c in checks if c.is_xfail)
    if failed > 0:
        return ("fail", failed, xfail)
    if xfail > 0:
        return ("xfail", 0, xfail)
    return ("pass", 0, 0)


def parse_docker_results(
    payload: Mapping[str, Any],
) -> tuple[dict[str, DockerGameResult], float | None]:
    """Parse JSON emitted by ``docker/scenarios/verify_game_configs.py``."""
    raw_games = payload.get("games")
    if not isinstance(raw_games, list):
        raise ValueError("Docker compatibility payload must contain a 'games' list.")

    elapsed = payload.get("elapsed_s")
    elapsed_s = float(elapsed) if isinstance(elapsed, (int, float)) else None
    results: dict[str, DockerGameResult] = {}

    for item in raw_games:
        if not isinstance(item, Mapping):
            continue
        domain = str(item.get("domain") or "").strip().lower()
        if not domain:
            continue

        parsed_checks: list[DockerCheckDetail] = []
        for raw_check in item.get("checks") or ():
            if not isinstance(raw_check, Mapping):
                continue
            raw_errors = raw_check.get("errors") or ()
            errors = tuple(str(e) for e in raw_errors) if isinstance(raw_errors, list) else ()
            xfail_raw = raw_check.get("xfail_reason")
            parsed_checks.append(
                DockerCheckDetail(
                    name=str(raw_check.get("name") or ""),
                    category=str(raw_check.get("category") or "game").strip().lower(),
                    passed=bool(raw_check.get("passed", False)),
                    details=str(raw_check.get("details") or ""),
                    errors=errors,
                    xfail_reason=str(xfail_raw) if xfail_raw else None,
                )
            )

        tools_checks = [c for c in parsed_checks if c.category == "tools"]
        ts_checks = [c for c in parsed_checks if c.category == "troubleshooting"]
        game_checks = [c for c in parsed_checks if c.category not in {"tools", "troubleshooting"}]

        game_status, game_failed, game_xfail = _classify_category(game_checks)
        tools_status, tools_failed, _ = _classify_category(tools_checks)
        ts_status, ts_failed, _ = _classify_category(ts_checks)

        total_checks = int(item.get("total_checks", len(parsed_checks)))
        failed_count = int(
            item.get(
                "failed_count",
                sum(1 for c in parsed_checks if not c.passed and not c.is_xfail),
            )
        )
        xfail_count = int(item.get("xfail_count", sum(1 for c in parsed_checks if c.is_xfail)))
        passed = bool(item.get("passed", failed_count == 0))

        results[domain] = DockerGameResult(
            domain=domain,
            passed=passed,
            game_status=game_status,
            tools_status=tools_status,
            troubleshooting_status=ts_status,
            game_failed_count=game_failed,
            game_xfail_count=game_xfail,
            tools_failed_count=tools_failed,
            troubleshooting_failed_count=ts_failed,
            total_checks=total_checks,
            failed_count=failed_count,
            xfail_count=xfail_count,
            checks=tuple(parsed_checks),
        )

    return results, elapsed_s


def load_docker_results_file(path: Path) -> tuple[dict[str, DockerGameResult], float | None]:
    """Read and parse a JSON file written by ``verify_game_configs.py``."""
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, Mapping):
        raise ValueError(f"Expected JSON object in Docker report: {path}")
    return parse_docker_results(raw)


def _select_latest_by_runtime(reports: Sequence[DiscussionReport]) -> tuple[DiscussionReport, ...]:
    """Select the most recent reviewed report per runtime, keeping runtimes distinct."""
    by_runtime: dict[str, DiscussionReport] = {}
    for report in reports:
        existing = by_runtime.get(report.runtime)
        if existing is None or _report_rank(report) > _report_rank(existing):
            by_runtime[report.runtime] = report

    runtime_order = {"Proton": 0, "Native Linux": 1, "Wine": 2, "Other": 3}
    return tuple(
        sorted(
            by_runtime.values(),
            key=lambda r: (runtime_order.get(r.runtime, 99), r.runtime.casefold()),
        )
    )


def _report_rank(
    report: DiscussionReport,
) -> tuple[tuple[int, int, int, int, int, tuple[tuple[int, int | str], ...]], str, int]:
    return (parse_version_sort_key(report.dmm_version), report.updated_at, report.number)


def build_compatibility_matrix(
    *,
    plugins: Sequence[BundledPluginInfo],
    docker_results: Mapping[str, DockerGameResult],
    discussions: Sequence[DiscussionReport],
    unmatched_discussions: Sequence[UnmatchedDiscussion],
    unreviewed_discussion_count: int,
    open_issues: Sequence[PluginIssueRef],
    release_label: str,
    revision: str,
    refreshed_at: str,
    repo_url: str | None = None,
    workflow_run_url: str | None = None,
    artifact_url: str | None = None,
    partial_run: bool = False,
    docker_elapsed_s: float | None = None,
) -> CompatibilityMatrix:
    """Combine bundled plugins, Docker results, Discussions, and open issues."""
    issues_by_domain: dict[str, list[PluginIssueRef]] = {}
    unattributed_issues: list[PluginIssueRef] = []

    for issue in sorted(open_issues, key=lambda item: item.number):
        if issue.matched_domains:
            for domain in issue.matched_domains:
                issues_by_domain.setdefault(domain, []).append(issue)
        else:
            unattributed_issues.append(issue)

    community_by_domain: dict[str, list[DiscussionReport]] = {}
    maintainer_by_domain: dict[str, list[DiscussionReport]] = {}
    for report in discussions:
        if report.tier == "maintainer":
            maintainer_by_domain.setdefault(report.domain, []).append(report)
        else:
            community_by_domain.setdefault(report.domain, []).append(report)

    rows: list[GameMatrixRow] = []
    for plugin in sorted(plugins, key=lambda p: (p.display_name.casefold(), p.domain)):
        comm_all = tuple(
            sorted(community_by_domain.get(plugin.domain, ()), key=_report_rank, reverse=True)
        )
        maint_all = tuple(
            sorted(maintainer_by_domain.get(plugin.domain, ()), key=_report_rank, reverse=True)
        )
        rows.append(
            GameMatrixRow(
                plugin=plugin,
                docker=docker_results.get(plugin.domain),
                open_issues=tuple(issues_by_domain.get(plugin.domain, ())),
                community_latest_by_runtime=_select_latest_by_runtime(comm_all),
                maintainer_latest_by_runtime=_select_latest_by_runtime(maint_all),
                all_community_reports=comm_all,
                all_maintainer_reports=maint_all,
            )
        )

    docker_tested = sum(1 for r in rows if r.docker is not None)
    docker_passed = sum(1 for r in rows if r.docker is not None and r.docker.passed)
    docker_failed = sum(1 for r in rows if r.docker is not None and not r.docker.passed)
    docker_xfail_games = sum(
        1 for r in rows if r.docker is not None and r.docker.passed and r.docker.xfail_count > 0
    )
    games_with_open_issues = sum(1 for r in rows if r.open_issues)
    community_verified_games = sum(1 for r in rows if r.community_latest_by_runtime)
    maintainer_verified_games = sum(1 for r in rows if r.maintainer_latest_by_runtime)

    summary = MatrixSummary(
        supported_games=len(rows),
        docker_tested=docker_tested,
        docker_passed=docker_passed,
        docker_failed=docker_failed,
        docker_xfail_games=docker_xfail_games,
        games_with_open_issues=games_with_open_issues,
        open_issue_count=len(open_issues),
        unattributed_issue_count=len(unattributed_issues),
        community_verified_games=community_verified_games,
        maintainer_verified_games=maintainer_verified_games,
        unreviewed_discussion_count=unreviewed_discussion_count,
        unmatched_discussion_count=len(unmatched_discussions),
    )

    return CompatibilityMatrix(
        release_label=release_label,
        revision=revision,
        refreshed_at=refreshed_at,
        repo_url=repo_url,
        workflow_run_url=workflow_run_url,
        artifact_url=artifact_url,
        partial_run=partial_run,
        summary=summary,
        rows=tuple(rows),
        unattributed_open_issues=tuple(unattributed_issues),
        unmatched_discussions=tuple(sorted(unmatched_discussions, key=lambda item: item.number)),
        docker_elapsed_s=docker_elapsed_s,
    )
