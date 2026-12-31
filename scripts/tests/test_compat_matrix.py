"""Tests for the Game Compatibility Matrix generator, publisher, workflow, and template."""

from __future__ import annotations

import io
import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlparse

import check_submission_template as submission_checker
import pytest
import yaml

from scripts import compat_matrix
from scripts.compat_tools.github_sources import (
    fetch_compatibility_discussions,
    fetch_open_plugin_issues,
    github_graphql,
    github_rest_json,
    parse_discussions,
    parse_open_plugin_issues,
)
from scripts.compat_tools.models import (
    COMPAT_MAINTAINER_LABEL,
    COMPAT_VERIFIED_LABEL,
    CONTINUATION_MARKER_PREFIX,
    MATRIX_MARKER,
    BundledPluginInfo,
    build_compatibility_matrix,
    load_bundled_plugins,
    parse_docker_results,
    parse_version_sort_key,
)
from scripts.compat_tools.publish import BOT_LOGIN, publish_matrix_issue
from scripts.compat_tools.render import (
    render_matrix_html,
    render_matrix_markdown,
    render_matrix_markdown_chunks,
    render_step_summary,
)

ROOT = Path(__file__).resolve().parents[2]


def _discussion_body(
    *,
    test_type: str = "Game",
    dmm_version: str = "0.3.1",
    install_method: str = "AppImage",
    distro: str = "Ubuntu 24.04",
    game_domain: str = "alpha_game",
    runtime: str = "Proton",
    game_result: str = "Pass",
    tools_result: str = "Pass",
    troubleshooting_result: str = "Not tested",
) -> str:
    return (
        f"### Test Type\n\n{test_type}\n\n"
        f"### DMM Version\n\n{dmm_version}\n\n"
        f"### Installation Method\n\n{install_method}\n\n"
        f"### Linux Distribution and Version\n\n{distro}\n\n"
        f"### Game Domain\n\n{game_domain}\n\n"
        f"### Game Runtime\n\n{runtime}\n\n"
        f"### Game\n\n{game_result}\n\n"
        f"### Tools\n\n{tools_result}\n\n"
        f"### Troubleshooting\n\n{troubleshooting_result}\n\n"
        "### Test Details\n\nTested deployment and clean removal."
    )


def _sample_docker_payload() -> dict[str, Any]:
    return {
        "elapsed_s": 4.25,
        "all_passed": False,
        "games": [
            {
                "domain": "alpha_game",
                "display_name": "Alpha Game",
                "passed": True,
                "total_checks": 4,
                "failed_count": 0,
                "xfail_count": 0,
                "checks": [
                    {"name": "portable_paths", "category": "paths", "passed": True},
                    {"name": "deploy_mod", "category": "deploy", "passed": True},
                    {"name": "tools_discovery", "category": "tools", "passed": True},
                    {
                        "name": "troubleshooting_graph",
                        "category": "troubleshooting",
                        "passed": True,
                    },
                ],
            },
            {
                "domain": "beta_game",
                "display_name": "Beta Game",
                "passed": False,
                "total_checks": 3,
                "failed_count": 1,
                "xfail_count": 0,
                "checks": [
                    {
                        "name": "deploy_mod",
                        "category": "deploy",
                        "passed": False,
                        "errors": ["expected file missing in staging target"],
                    },
                    {
                        "name": "troubleshooting_graph",
                        "category": "troubleshooting",
                        "passed": True,
                    },
                ],
            },
            {
                "domain": "gamma_game",
                "display_name": "Gamma Game",
                "passed": True,
                "total_checks": 2,
                "failed_count": 0,
                "xfail_count": 1,
                "checks": [
                    {
                        "name": "known_edge_case",
                        "category": "deploy",
                        "passed": False,
                        "xfail_reason": "pending upstream layout change",
                    },
                    {
                        "name": "troubleshooting_graph",
                        "category": "troubleshooting",
                        "passed": True,
                    },
                ],
            },
        ],
    }


def test_load_bundled_plugins_excludes_generic_and_internal_dirs(tmp_path: Path) -> None:
    for name, display in (
        ("beta_game", "Beta Game"),
        ("alpha_game", "Alpha Game"),
        ("generic", "Generic"),
    ):
        d = tmp_path / name
        d.mkdir()
        (d / "game.yaml").write_text(
            f"domain_name: {name}\ndisplay_name: {display}\n", encoding="utf-8"
        )
    (tmp_path / "alpha_game" / "tools.yaml").write_text("tools: []\n", encoding="utf-8")
    (tmp_path / "alpha_game" / "troubleshoot.yaml").write_text("steps: []\n", encoding="utf-8")
    (tmp_path / "_workflows").mkdir()

    plugins = load_bundled_plugins(tmp_path)
    assert [p.domain for p in plugins] == ["alpha_game", "beta_game"]
    assert plugins[0].has_tools_config is True
    assert plugins[0].has_troubleshoot_config is True
    assert plugins[1].has_tools_config is False


def test_parse_docker_results_splits_game_tools_and_troubleshooting() -> None:
    parsed, elapsed = parse_docker_results(_sample_docker_payload())
    assert elapsed == pytest.approx(4.25)

    alpha = parsed["alpha_game"]
    assert alpha.passed is True
    assert alpha.game_status == "pass"
    assert alpha.tools_status == "pass"
    assert alpha.troubleshooting_status == "pass"

    beta = parsed["beta_game"]
    assert beta.passed is False
    assert beta.game_status == "fail"
    assert beta.game_failed_count == 1
    assert beta.tools_status == "n/a"
    assert beta.troubleshooting_status == "pass"

    gamma = parsed["gamma_game"]
    assert gamma.passed is True
    assert gamma.game_status == "xfail"
    assert gamma.game_xfail_count == 1
    assert gamma.tools_status == "n/a"


def test_parse_discussions_enforces_verified_gate_tiers_and_runtime_separation() -> None:
    raw_discussions = [
        # Closed but missing compat-verified -> must be excluded (trust gate).
        {
            "number": 1,
            "title": "Unreviewed closed report",
            "url": "https://github.com/example/repo/discussions/1",
            "body": _discussion_body(game_domain="alpha_game"),
            "createdAt": "2026-01-01T00:00:00Z",
            "updatedAt": "2026-01-01T00:00:00Z",
            "closed": True,
            "authorAssociation": "NONE",
            "author": {"login": "rando"},
            "labels": {"nodes": []},
        },
        # Distro-only verified discussion -> ignored cleanly without unmatched warning.
        {
            "number": 2,
            "title": "Distro test",
            "url": "https://github.com/example/repo/discussions/2",
            "body": _discussion_body(test_type="Distro", game_domain=""),
            "createdAt": "2026-01-02T00:00:00Z",
            "updatedAt": "2026-01-02T00:00:00Z",
            "closed": False,
            "authorAssociation": "NONE",
            "author": {"login": "tester1"},
            "labels": {"nodes": [{"name": COMPAT_VERIFIED_LABEL}]},
        },
        # Community Proton v0.2.0 (older) + v0.3.1 (newer) + Native Linux v0.3.1.
        {
            "number": 3,
            "title": "Old proton pass",
            "url": "https://github.com/example/repo/discussions/3",
            "body": _discussion_body(
                game_domain="`alpha_game`", runtime="Proton", dmm_version="0.2.0"
            ),
            "createdAt": "2026-01-03T00:00:00Z",
            "updatedAt": "2026-01-03T00:00:00Z",
            "closed": True,
            "authorAssociation": "CONTRIBUTOR",
            "author": {"login": "tester1"},
            "labels": {"nodes": [{"name": COMPAT_VERIFIED_LABEL}]},
        },
        {
            "number": 4,
            "title": "Newer proton fail",
            "url": "https://github.com/example/repo/discussions/4",
            "body": _discussion_body(
                game_domain="alpha_game",
                runtime="Proton",
                dmm_version="0.3.1",
                game_result="Fail",
                tools_result="Pass",
                troubleshooting_result="Not applicable",
            ),
            "createdAt": "2026-01-04T00:00:00Z",
            "updatedAt": "2026-01-04T00:00:00Z",
            "closed": False,
            "authorAssociation": "NONE",
            "author": {"login": "tester2"},
            "labels": {"nodes": [{"name": COMPAT_VERIFIED_LABEL}]},
        },
        {
            "number": 5,
            "title": "Native Linux pass",
            "url": "https://github.com/example/repo/discussions/5",
            "body": _discussion_body(
                test_type="Both",
                game_domain="alpha_game",
                runtime="Native Linux",
                dmm_version="0.3.1",
                game_result="Pass",
                tools_result="Not applicable",
            ),
            "createdAt": "2026-01-05T00:00:00Z",
            "updatedAt": "2026-01-05T00:00:00Z",
            "closed": False,
            "authorAssociation": "NONE",
            "author": {"login": "tester3"},
            "labels": {"nodes": [{"name": COMPAT_VERIFIED_LABEL}]},
        },
        # Maintainer via authorAssociation OWNER.
        {
            "number": 6,
            "title": "Maintainer proton pass",
            "url": "https://github.com/example/repo/discussions/6",
            "body": _discussion_body(
                game_domain="alpha_game",
                runtime="Proton",
                dmm_version="0.3.1",
                game_result="Pass",
                tools_result="Pass",
                troubleshooting_result="Pass",
            ),
            "createdAt": "2026-01-06T00:00:00Z",
            "updatedAt": "2026-01-06T00:00:00Z",
            "closed": True,
            "authorAssociation": "OWNER",
            "author": {"login": "maint1"},
            "labels": {"nodes": [{"name": COMPAT_VERIFIED_LABEL}]},
        },
        # Maintainer via compat-maintainer label override.
        {
            "number": 7,
            "title": "Maintainer override beta",
            "url": "https://github.com/example/repo/discussions/7",
            "body": _discussion_body(
                game_domain="beta_game", runtime="Proton", dmm_version="0.3.1"
            ),
            "createdAt": "2026-01-07T00:00:00Z",
            "updatedAt": "2026-01-07T00:00:00Z",
            "closed": False,
            "authorAssociation": "NONE",
            "author": {"login": "guest"},
            "labels": {
                "nodes": [
                    {"name": COMPAT_VERIFIED_LABEL},
                    {"name": COMPAT_MAINTAINER_LABEL},
                ]
            },
        },
        # Reviewed discussion with typo domain -> surfaced in unmatched diagnostics.
        {
            "number": 8,
            "title": "Typo domain report",
            "url": "https://github.com/example/repo/discussions/8",
            "body": _discussion_body(game_domain="unknown_game"),
            "createdAt": "2026-01-08T00:00:00Z",
            "updatedAt": "2026-01-08T00:00:00Z",
            "closed": False,
            "authorAssociation": "NONE",
            "author": {"login": "tester4"},
            "labels": {"nodes": [{"name": COMPAT_VERIFIED_LABEL}]},
        },
    ]

    bundle = parse_discussions(raw_discussions, ["alpha_game", "beta_game"])
    assert bundle.unreviewed_count == 1
    assert len(bundle.unmatched) == 1
    assert bundle.unmatched[0].number == 8
    assert bundle.unmatched[0].raw_domain == "unknown_game"

    by_num = {r.number: r for r in bundle.reports}
    assert set(by_num) == {3, 4, 5, 6, 7}
    assert by_num[4].tier == "community"
    assert by_num[4].game_result == "Fail"
    assert by_num[6].tier == "maintainer"
    assert by_num[7].tier == "maintainer"

    matrix = build_compatibility_matrix(
        plugins=[
            BundledPluginInfo("alpha_game", "Alpha Game", True, True),
            BundledPluginInfo("beta_game", "Beta Game"),
        ],
        docker_results={},
        discussions=bundle.reports,
        unmatched_discussions=bundle.unmatched,
        unreviewed_discussion_count=bundle.unreviewed_count,
        open_issues=(),
        release_label="v0.4.0",
        revision="abcdef1234567",
        refreshed_at="2026-12-31T08:00:00Z",
    )
    alpha_row = matrix.rows[0]
    # Community keeps Proton (#4 newer than #3) and Native Linux (#5) distinct.
    assert [
        (r.runtime, r.number, r.game_result) for r in alpha_row.community_latest_by_runtime
    ] == [
        ("Proton", 4, "Fail"),
        ("Native Linux", 5, "Pass"),
    ]
    assert [(r.runtime, r.number) for r in alpha_row.maintainer_latest_by_runtime] == [
        ("Proton", 6),
    ]


def test_version_sort_key_orders_semver_prerelease_build_and_hashes() -> None:
    assert parse_version_sort_key("0.4.0") > parse_version_sort_key("0.4.0-alpha.1")
    assert parse_version_sort_key("0.4.0-alpha.10") > parse_version_sort_key("0.4.0-alpha.2")
    assert parse_version_sort_key("0.4.0+build1") == parse_version_sort_key("0.4.0")
    assert parse_version_sort_key("v0.10.0") > parse_version_sort_key("v0.9.9")
    assert parse_version_sort_key("v0.3.1 (pre-release)") == parse_version_sort_key("0.3.1")
    assert parse_version_sort_key("0.1.0") > parse_version_sort_key("abc1234")
    # Non-semver commit hashes share the same key so updatedAt breaks ties chronologically.
    assert parse_version_sort_key("ff12345") == parse_version_sort_key("01abcdef")


def test_subheadings_in_details_do_not_clobber_form_verdicts_or_domains() -> None:
    discussion_body = (
        _discussion_body(
            game_domain="alpha_game",
            runtime="`Native Linux`",
            game_result="Pass",
            tools_result="Pass",
            troubleshooting_result="Pass",
        )
        + "\n\n#### Game\nNotes about gameplay.\n\n#### Tools\nNotes about tools.\n"
    )
    bundle = parse_discussions(
        [
            {
                "number": 50,
                "title": "Detailed report",
                "url": "https://github.com/example/repo/discussions/50",
                "body": discussion_body,
                "createdAt": "2026-01-01T00:00:00Z",
                "updatedAt": "2026-01-01T00:00:00Z",
                "closed": False,
                "authorAssociation": "NONE",
                "author": {"login": "tester"},
                "labels": {"nodes": [{"name": COMPAT_VERIFIED_LABEL}]},
            }
        ],
        ["alpha_game"],
    )
    assert len(bundle.reports) == 1
    report = bundle.reports[0]
    assert report.runtime == "Native Linux"
    assert report.game_result == "Pass"
    assert report.tools_result == "Pass"
    assert report.troubleshooting_result == "Pass"

    issue_body = (
        "### Summary\nBroken rule.\n\n"
        "### Game Domain(s) (optional)\nalpha_game\n\n"
        "### Details\n#### Game Domain(s) (optional)\nbeta_game\n"
    )
    issues = parse_open_plugin_issues(
        [
            {
                "number": 51,
                "state": "open",
                "title": "Subheading test",
                "html_url": "https://github.com/example/repo/issues/51",
                "body": issue_body,
            }
        ],
        ["alpha_game", "beta_game"],
    )
    assert issues[0].matched_domains == ("alpha_game",)


def test_parse_open_plugin_issues_handles_single_multi_and_unattributed() -> None:
    raw_issues = [
        # Single domain match.
        {
            "number": 10,
            "state": "open",
            "title": "Alpha rule bug",
            "html_url": "https://github.com/example/repo/issues/10",
            "body": "### Summary\nBroken.\n\n### Game Domain(s) (optional)\n`alpha_game`\n",
        },
        # Comma-separated multi-domain match.
        {
            "number": 11,
            "state": "open",
            "title": "Shared transform bug",
            "html_url": "https://github.com/example/repo/issues/11",
            "body": (
                "### Summary\nShared issue.\n\n"
                "### Game Domain(s) (optional)\nalpha_game, beta_game\n\n"
                "### Multiple Configurations (optional)\n"
                "- [x] This issue affects multiple game configurations\n"
            ),
        },
        # Multiple configs checked with no explicit domains -> unattributed multi-config.
        {
            "number": 12,
            "state": "open",
            "title": "All configs fail on uppercase extension",
            "html_url": "https://github.com/example/repo/issues/12",
            "body": (
                "### Summary\nAcross plugins.\n\n"
                "### Game Domain(s) (optional)\n_No response_\n\n"
                "### Multiple Configurations (optional)\n"
                "- [x] This issue affects multiple game configurations\n"
            ),
        },
        # Legacy free-text issue without domain field -> unattributed.
        {
            "number": 13,
            "state": "open",
            "title": "Legacy plugin report",
            "html_url": "https://github.com/example/repo/issues/13",
            "body": "### Summary\nSomething is wrong.\n### Details\nMore details.",
        },
        # Pull request and closed issue must be ignored.
        {
            "number": 14,
            "state": "open",
            "title": "Fix PR",
            "html_url": "https://github.com/example/repo/pull/14",
            "pull_request": {},
            "body": "### Game Domain(s) (optional)\nalpha_game",
        },
        {
            "number": 15,
            "state": "closed",
            "title": "Closed bug",
            "html_url": "https://github.com/example/repo/issues/15",
            "body": "### Game Domain(s) (optional)\nalpha_game",
        },
    ]

    parsed = parse_open_plugin_issues(raw_issues, ["alpha_game", "beta_game"])
    by_num = {i.number: i for i in parsed}
    assert set(by_num) == {10, 11, 12, 13}
    assert by_num[10].matched_domains == ("alpha_game",)
    assert by_num[10].multiple_configs is False
    assert by_num[11].matched_domains == ("alpha_game", "beta_game")
    assert by_num[11].multiple_configs is True
    assert by_num[12].matched_domains == ()
    assert by_num[12].multiple_configs is True
    assert by_num[13].matched_domains == ()
    assert by_num[13].multiple_configs is False


def test_render_markdown_html_json_roundtrip_and_escaping() -> None:
    docker_results, elapsed = parse_docker_results(_sample_docker_payload())
    plugins = [
        BundledPluginInfo("alpha_game", "Alpha | <Game>", True, True),
        BundledPluginInfo("beta_game", "Beta Game", False, True),
        BundledPluginInfo("gamma_game", "Gamma Game", False, True),
    ]
    bundle = parse_discussions(
        [
            {
                "number": 20,
                "title": "Verified report",
                "url": "https://github.com/example/repo/discussions/20",
                "body": _discussion_body(game_domain="alpha_game", runtime="Proton"),
                "createdAt": "2026-01-01T00:00:00Z",
                "updatedAt": "2026-01-02T00:00:00Z",
                "closed": False,
                "authorAssociation": "OWNER",
                "author": {"login": "maint"},
                "labels": {"nodes": [{"name": COMPAT_VERIFIED_LABEL}]},
            }
        ],
        [p.domain for p in plugins],
    )
    issues = parse_open_plugin_issues(
        [
            {
                "number": 30,
                "state": "open",
                "title": "XSS <script>alert(1)</script> | pipe",
                "html_url": "javascript:alert(1)",
                "body": "### Multiple Configurations (optional)\n- [x] This issue affects multiple game configurations",
            }
        ],
        [p.domain for p in plugins],
    )
    matrix = build_compatibility_matrix(
        plugins=plugins,
        docker_results=docker_results,
        discussions=bundle.reports,
        unmatched_discussions=bundle.unmatched,
        unreviewed_discussion_count=bundle.unreviewed_count,
        open_issues=issues,
        release_label="v0.4.0",
        revision="0123456789abcdef",
        refreshed_at="2026-12-31T08:00:00Z",
        repo_url="https://github.com/example/repo",
        workflow_run_url="https://github.com/example/repo/actions/runs/99",
        artifact_url="https://github.com/example/repo/actions/runs/99/artifacts/7",
        docker_elapsed_s=elapsed,
    )

    md = render_matrix_markdown(matrix)
    assert md.startswith(MATRIX_MARKER)
    assert "Alpha \\| &lt;Game&gt;" in md
    assert "`G: Fail (1)`" in md
    assert "`G: XFail (1)`" in md
    assert "javascript:alert(1)" not in md
    assert "Download filterable HTML & JSON compatibility reports" in md

    html = render_matrix_html(matrix)
    assert "<script>alert(1)</script>" not in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html
    assert "javascript:alert(1)" not in html
    assert 'data-flags="docker-fail unverified"' in html

    summary_md = render_step_summary(
        matrix, published_url="https://github.com/example/repo/issues/50"
    )
    assert "Docker Verification Failures" in summary_md
    assert "`beta_game`" in summary_md

    # Round-trip JSON serialization with artifact URL override.
    rebuilt = compat_matrix.matrix_from_json_dict(
        matrix.to_json_dict(),
        artifact_url_override="https://github.com/example/repo/actions/runs/99/artifacts/888",
    )
    assert rebuilt.artifact_url == "https://github.com/example/repo/actions/runs/99/artifacts/888"
    assert rebuilt.summary == matrix.summary
    assert len(rebuilt.rows) == 3


def test_markdown_chunking_splits_into_continuation_comments_under_budget() -> None:
    plugins = [BundledPluginInfo(f"game_{i:03d}", f"Synthetic Game {i:03d}") for i in range(40)]
    docker_results = {
        p.domain: parse_docker_results(
            {
                "games": [
                    {
                        "domain": p.domain,
                        "passed": True,
                        "checks": [{"name": "paths", "category": "paths", "passed": True}],
                    }
                ]
            }
        )[0][p.domain]
        for p in plugins
    }
    matrix = build_compatibility_matrix(
        plugins=plugins,
        docker_results=docker_results,
        discussions=(),
        unmatched_discussions=(),
        unreviewed_discussion_count=0,
        open_issues=(),
        release_label="v0.4.0",
        revision="abcdef1234567",
        refreshed_at="2026-12-31T08:00:00Z",
        artifact_url="https://github.com/example/repo/actions/runs/1/artifacts/2",
    )

    body, comments = render_matrix_markdown_chunks(matrix, max_chars=2_200)
    assert body.startswith(MATRIX_MARKER)
    assert len(body) <= 2_200
    assert len(comments) >= 2
    for idx, comment in enumerate(comments, start=2):
        assert comment.startswith(f"{CONTINUATION_MARKER_PREFIX}{idx} -->")
        assert len(comment) <= 2_200
    # Every game domain appears across main body + continuation comments.
    combined = body + "\n".join(comments)
    for plugin in plugins:
        assert f"`{plugin.domain}`" in combined


class _FakeResponse:
    def __init__(self, payload: Any) -> None:
        self._raw = b"" if payload is None else json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(self, *args: object) -> None:
        return None


class _FakeGitHubServer:
    """In-memory mock for GitHub REST and GraphQL endpoints."""

    def __init__(self) -> None:
        self.issues: dict[int, dict[str, Any]] = {}
        self.comments: dict[int, list[dict[str, Any]]] = {}
        self.next_issue = 100
        self.next_comment = 500
        self.calls: list[tuple[str, str]] = []
        self.discussions_pages: list[dict[str, Any]] = []
        self.categories: list[dict[str, str]] = []

    def __call__(self, req: Any, timeout: int = 30) -> _FakeResponse:
        method = req.get_method()
        parsed = urlparse(req.full_url)
        path = parsed.path
        qs = parse_qs(parsed.query)
        payload: dict[str, Any] = json.loads(req.data.decode("utf-8")) if req.data else {}
        self.calls.append((method, path))

        if path == "/graphql":
            query = str(payload["query"])
            if "discussionCategories" in query:
                return _FakeResponse(
                    {"data": {"repository": {"discussionCategories": {"nodes": self.categories}}}}
                )
            cursor = payload["variables"].get("cursor")
            idx = 0 if cursor is None else int(cursor)
            return _FakeResponse(
                {"data": {"repository": {"discussions": self.discussions_pages[idx]}}}
            )

        if path == "/repos/example/repo/issues" and method == "GET":
            page = int(qs.get("page", ["1"])[0])
            if page > 1:
                return _FakeResponse([])
            creator = qs.get("creator", [None])[0]
            result = [
                issue
                for issue in self.issues.values()
                if issue.get("state", "open") == "open"
                and (creator is None or issue.get("user", {}).get("login") == creator)
            ]
            return _FakeResponse(result)

        if path == "/repos/example/repo/issues" and method == "POST":
            num = self.next_issue
            self.next_issue += 1
            issue = {
                "number": num,
                "title": payload["title"],
                "body": payload["body"],
                "state": "open",
                "user": {"login": BOT_LOGIN},
                "html_url": f"https://github.com/example/repo/issues/{num}",
            }
            self.issues[num] = issue
            self.comments[num] = []
            return _FakeResponse(issue)

        match_issue = re.fullmatch(r"/repos/example/repo/issues/(\d+)", path)
        if match_issue and method == "PATCH":
            num = int(match_issue.group(1))
            self.issues[num]["title"] = payload["title"]
            self.issues[num]["body"] = payload["body"]
            return _FakeResponse(self.issues[num])

        match_comments = re.fullmatch(r"/repos/example/repo/issues/(\d+)/comments", path)
        if match_comments and method == "GET":
            page = int(qs.get("page", ["1"])[0])
            if page > 1:
                return _FakeResponse([])
            return _FakeResponse(list(self.comments.get(int(match_comments.group(1)), [])))

        if match_comments and method == "POST":
            num = int(match_comments.group(1))
            cid = self.next_comment
            self.next_comment += 1
            comment = {"id": cid, "user": {"login": BOT_LOGIN}, "body": payload["body"]}
            self.comments.setdefault(num, []).append(comment)
            return _FakeResponse(comment)

        match_comment = re.fullmatch(r"/repos/example/repo/issues/comments/(\d+)", path)
        if match_comment and method == "PATCH":
            cid = int(match_comment.group(1))
            for clist in self.comments.values():
                for c in clist:
                    if c["id"] == cid:
                        c["body"] = payload["body"]
                        return _FakeResponse(c)
        if match_comment and method == "DELETE":
            cid = int(match_comment.group(1))
            for num, clist in self.comments.items():
                self.comments[num] = [c for c in clist if c["id"] != cid]
            return _FakeResponse(None)

        raise AssertionError(f"Unhandled fake GitHub call: {method} {path}")


def test_publish_ignores_human_spoof_issue_and_syncs_continuation_comments() -> None:
    server = _FakeGitHubServer()
    # Human-authored issue trying to spoof the marker must NOT be touched.
    server.issues[1] = {
        "number": 1,
        "title": "Human spoof",
        "body": f"{MATRIX_MARKER}\nspoof",
        "state": "open",
        "user": {"login": "some-user"},
        "html_url": "https://github.com/example/repo/issues/1",
    }

    first = publish_matrix_issue(
        "example/repo",
        body=f"{MATRIX_MARKER}\nbody v1",
        continuation_comments=[
            f"{CONTINUATION_MARKER_PREFIX}2 -->\npart 2 v1",
            f"{CONTINUATION_MARKER_PREFIX}3 -->\npart 3 v1",
        ],
        token="tok",
        opener=server,
    )
    assert first.created is True
    assert first.issue_number == 100
    assert first.continuation_comments_count == 2
    assert server.issues[1]["body"] == f"{MATRIX_MARKER}\nspoof"

    # Add a human comment on the bot issue; shrinking parts must preserve human comment.
    server.comments[100].append({"id": 999, "user": {"login": "human"}, "body": "nice matrix!"})

    second = publish_matrix_issue(
        "example/repo",
        body=f"{MATRIX_MARKER}\nbody v2",
        continuation_comments=[f"{CONTINUATION_MARKER_PREFIX}2 -->\npart 2 v2"],
        token="tok",
        opener=server,
    )
    assert second.created is False
    assert second.issue_number == 100
    assert second.continuation_comments_count == 1
    assert second.deleted_comments_count == 1
    remaining_bodies = [c["body"] for c in server.comments[100]]
    assert remaining_bodies == [f"{CONTINUATION_MARKER_PREFIX}2 -->\npart 2 v2", "nice matrix!"]


def test_fetch_discussions_and_issues_paginate_cleanly() -> None:
    server = _FakeGitHubServer()
    server.categories = [{"id": "CAT_1", "slug": "compatibility-testing"}]
    server.discussions_pages = [
        {"pageInfo": {"hasNextPage": True, "endCursor": "1"}, "nodes": [{"number": 1}]},
        {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": [{"number": 2}]},
    ]
    fetched = fetch_compatibility_discussions("example/repo", token="tok", opener=server)
    assert [d["number"] for d in fetched] == [1, 2]

    server.issues[10] = {"number": 10, "state": "open", "title": "Bug", "user": {"login": "u"}}
    server.issues[11] = {
        "number": 11,
        "state": "open",
        "title": "PR",
        "pull_request": {},
        "user": {"login": "u"},
    }
    issues = fetch_open_plugin_issues("example/repo", token="tok", opener=server)
    assert [i["number"] for i in issues] == [10]


def test_cli_generate_and_publish_refuse_partial_or_missing_docker_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    plugins_dir = tmp_path / "plugins"
    for name in ("alpha_game", "beta_game"):
        d = plugins_dir / name
        d.mkdir(parents=True)
        (d / "game.yaml").write_text(
            f"domain_name: {name}\ndisplay_name: {name.title()}\n", encoding="utf-8"
        )
    docker_json = tmp_path / "docker.json"
    docker_json.write_text(json.dumps(_sample_docker_payload()), encoding="utf-8")
    out_dir = tmp_path / "out"

    rc = compat_matrix.main(
        [
            "generate",
            "--plugins-dir",
            str(plugins_dir),
            "--docker-json",
            str(docker_json),
            "--offline",
            "--games",
            "alpha_game",
            "--output-dir",
            str(out_dir),
        ]
    )
    assert rc == 0
    assert (out_dir / "compat-matrix.json").is_file()
    assert (out_dir / "compat-matrix.html").is_file()
    assert (out_dir / "compat-matrix.md").is_file()

    monkeypatch.setenv("GH_TOKEN", "dummy-token")
    rc_pub = compat_matrix.main(
        ["publish", "--matrix-json", str(out_dir / "compat-matrix.json"), "--repo", "example/repo"]
    )
    assert rc_pub == 1
    assert "partial (--games) run" in capsys.readouterr().err

    # Also refuse publishing when no Docker verification results were supplied.
    out_no_docker = tmp_path / "out_no_docker"
    assert (
        compat_matrix.main(
            [
                "generate",
                "--plugins-dir",
                str(plugins_dir),
                "--offline",
                "--output-dir",
                str(out_no_docker),
            ]
        )
        == 0
    )
    rc_no_docker = compat_matrix.main(
        [
            "publish",
            "--matrix-json",
            str(out_no_docker / "compat-matrix.json"),
            "--repo",
            "example/repo",
        ]
    )
    assert rc_no_docker == 1
    assert "incomplete Docker verification results (0/2 tested)" in capsys.readouterr().err


def test_compat_matrix_workflow_is_manual_only_and_pins_actions() -> None:
    wf = yaml.safe_load((ROOT / ".github/workflows/compat-matrix.yml").read_text(encoding="utf-8"))
    events = wf.get("on", wf.get(True))
    assert list(events.keys()) == ["workflow_dispatch"]
    inputs = events["workflow_dispatch"]["inputs"]
    assert inputs["publish_issue"]["default"] is False
    assert "release_label" in inputs
    assert "games" in inputs

    assert wf["permissions"] == {"contents": "read"}
    assert wf["jobs"]["verify"]["permissions"] == {"contents": "read"}
    assert wf["jobs"]["matrix"]["permissions"] == {
        "contents": "read",
        "discussions": "read",
        "issues": "write",
    }
    assert (
        wf["concurrency"]["group"]
        == "compat-matrix-${{ inputs.publish_issue && 'publish' || github.ref }}"
    )

    sha_pin_re = re.compile(r"^[^@]+@[0-9a-f]{40}$")
    for job in wf["jobs"].values():
        for step in job["steps"]:
            uses = step.get("uses")
            if uses:
                assert sha_pin_re.match(uses), f"Action must be pinned to a full SHA: {uses}"

    # Verify headless container invocation bypasses dmm-entrypoint.sh / dbus-run-session
    # so arbitrary host UIDs (e.g. GitHub Actions runner UID 1001) succeed without /etc/passwd entry.
    docker_step = next(
        step
        for step in wf["jobs"]["verify"]["steps"]
        if step.get("name") == "Execute offline game-config compatibility suite"
    )
    assert "--entrypoint /opt/venv/bin/python" in docker_step["run"]
    assert "-e HOME=/home/dev" in docker_step["run"]


def test_markdown_escaping_blocks_link_image_and_backtick_injection() -> None:
    plugins = [BundledPluginInfo("alpha_game", "Alpha Game")]
    bundle = parse_discussions(
        [
            {
                "number": 70,
                "title": "Injected version",
                "url": "https://github.com/example/repo/discussions/70",
                "body": _discussion_body(
                    game_domain="alpha_game",
                    dmm_version="0.3.1` [evil](https://evil.example) `x",
                ),
                "createdAt": "2026-01-01T00:00:00Z",
                "updatedAt": "2026-01-01T00:00:00Z",
                "closed": False,
                "authorAssociation": "NONE",
                "author": {"login": "u"},
                "labels": {"nodes": [{"name": COMPAT_VERIFIED_LABEL}]},
            }
        ],
        ["alpha_game"],
    )
    issues = parse_open_plugin_issues(
        [
            {
                "number": 71,
                "state": "open",
                "title": "x* [Official Patch](https://evil.example) ![t](https://evil.example/p.png) *y",
                "html_url": "https://github.com/example/repo/issues/71",
                "body": "### Multiple Configurations (optional)\n- [x] This issue affects multiple game configurations",
            }
        ],
        ["alpha_game"],
    )
    matrix = build_compatibility_matrix(
        plugins=plugins,
        docker_results={},
        discussions=bundle.reports,
        unmatched_discussions=(),
        unreviewed_discussion_count=0,
        open_issues=issues,
        release_label="v0.4.0`break",
        revision="abcdef1234567",
        refreshed_at="2026-12-31T08:00:00Z",
    )
    md = render_matrix_markdown(matrix)
    assert "[Official Patch](https://evil.example)" not in md
    assert "![t](https://evil.example/p.png)" not in md
    assert "\\[Official Patch\\]\\(https://evil.example\\)" in md
    # Backticks inside dmm_version and release_label are fenced with double backticks.
    assert "``0.3.1` [evil](https://evil.example) `x``" in md
    assert "``v0.4.0`break``" in md


def test_large_footer_splits_across_continuation_comments_within_budget() -> None:
    plugins = [BundledPluginInfo("alpha_game", "Alpha Game")]
    issues = parse_open_plugin_issues(
        [
            {
                "number": 200 + i,
                "state": "open",
                "title": f"Cross-plugin bug report number {i:02d} with extra descriptive detail",
                "html_url": f"https://github.com/example/repo/issues/{200 + i}",
                "body": "### Multiple Configurations (optional)\n- [x] This issue affects multiple game configurations",
            }
            for i in range(35)
        ],
        ["alpha_game"],
    )
    matrix = build_compatibility_matrix(
        plugins=plugins,
        docker_results={},
        discussions=(),
        unmatched_discussions=(),
        unreviewed_discussion_count=0,
        open_issues=issues,
        release_label="v0.4.0",
        revision="abcdef1234567",
        refreshed_at="2026-12-31T08:00:00Z",
    )
    body, comments = render_matrix_markdown_chunks(matrix, max_chars=2_400)
    assert len(body) <= 2_400
    assert "Additional sections continue" in body
    assert len(comments) >= 2
    for idx, comment in enumerate(comments, start=2):
        assert comment.startswith(f"{CONTINUATION_MARKER_PREFIX}{idx} -->")
        assert len(comment) <= 2_400


def test_github_api_error_paths_and_publisher_guardrails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def _http_error_opener(req: Any, timeout: int = 30) -> Any:
        raise HTTPError(
            req.full_url,
            422,
            "Unprocessable Entity",
            {},  # type: ignore[arg-type]
            io.BytesIO(b'{"message": "Body is too long"}'),
        )

    with pytest.raises(RuntimeError, match="HTTP 422: Body is too long"):
        github_rest_json(
            "https://api.github.com/repos/example/repo/issues", token="t", opener=_http_error_opener
        )

    def _graphql_error_opener(req: Any, timeout: int = 30) -> _FakeResponse:
        return _FakeResponse({"errors": [{"message": "API rate limit exceeded"}]})

    with pytest.raises(RuntimeError, match="API rate limit exceeded"):
        github_graphql("query { viewer { login } }", {}, token="t", opener=_graphql_error_opener)

    with pytest.raises(ValueError, match="bot ownership marker"):
        publish_matrix_issue("example/repo", body="no marker", continuation_comments=(), token="t")

    with pytest.raises(ValueError, match="continuation marker"):
        publish_matrix_issue(
            "example/repo",
            body=f"{MATRIX_MARKER}\nok",
            continuation_comments=["missing marker"],
            token="t",
        )

    # Partial Docker coverage (1 of 2 bundled games tested) must be refused by CLI publish.
    plugins_dir = tmp_path / "plugins"
    for name in ("alpha_game", "beta_game"):
        d = plugins_dir / name
        d.mkdir(parents=True)
        (d / "game.yaml").write_text(
            f"domain_name: {name}\ndisplay_name: {name.title()}\n", encoding="utf-8"
        )
    subset_docker = tmp_path / "subset_docker.json"
    subset_docker.write_text(
        json.dumps(
            {
                "games": [
                    {
                        "domain": "alpha_game",
                        "passed": True,
                        "checks": [{"name": "paths", "category": "paths", "passed": True}],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    out_dir = tmp_path / "out_subset"
    assert (
        compat_matrix.main(
            [
                "generate",
                "--plugins-dir",
                str(plugins_dir),
                "--docker-json",
                str(subset_docker),
                "--offline",
                "--output-dir",
                str(out_dir),
            ]
        )
        == 0
    )
    monkeypatch.setenv("GH_TOKEN", "dummy-token")
    rc = compat_matrix.main(
        [
            "publish",
            "--matrix-json",
            str(out_dir / "compat-matrix.json"),
            "--repo",
            "example/repo",
        ]
    )
    assert rc == 1
    assert "incomplete Docker verification results (1/2 tested)" in capsys.readouterr().err


def test_workflow_input_guard_rejects_partial_publish_and_flag_injection() -> None:
    wf = yaml.safe_load((ROOT / ".github/workflows/compat-matrix.yml").read_text(encoding="utf-8"))
    guard_script = wf["jobs"]["verify"]["steps"][0]["run"]

    def _run_guard(games: str, publish: str) -> subprocess.CompletedProcess[str]:
        env = {**os.environ, "INPUT_GAMES": games, "PUBLISH_ISSUE": publish}
        return subprocess.run(["bash", "-c", guard_script], env=env, capture_output=True, text=True)

    assert _run_guard("", "true").returncode == 0
    assert _run_guard("   \t\n ", "true").returncode == 0
    assert _run_guard("alpha_game beta_game", "false").returncode == 0
    assert _run_guard("alpha_game", "true").returncode != 0
    assert _run_guard("--all-plugins", "false").returncode != 0
    assert _run_guard("alpha;rm", "false").returncode != 0


def test_game_plugin_bug_template_optional_domain_and_multiconfig_fields() -> None:
    form = yaml.safe_load(
        (ROOT / ".github/ISSUE_TEMPLATE/game_plugin_bug.yml").read_text(encoding="utf-8")
    )
    by_id = {field["id"]: field for field in form["body"] if "id" in field}
    assert "game_domains" in by_id
    assert not by_id["game_domains"].get("validations", {}).get("required")
    assert "multiple_configs" in by_id
    assert by_id["multiple_configs"]["type"] == "checkboxes"
    assert not by_id["multiple_configs"].get("validations", {}).get("required")

    # Submitting only required Summary and Details still passes template validation.
    minimal_body = (
        "### Summary\nDeployment rule skipped file.\n\n### Details\nExpected file in mods/."
    )
    assert submission_checker.issue_errors(minimal_body) == []
