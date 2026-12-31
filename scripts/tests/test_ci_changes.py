"""Unit tests for fail-closed CI path classification (scripts/ci_changes.py)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.ci_changes import ZERO_SHA, classify_paths, compute_plan

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/ci_changes.py"


@pytest.fixture
def git_repo(tmp_path: Path):
    def git(*args: str) -> str:
        result = subprocess.run(
            ["git", *args], cwd=tmp_path, check=True, capture_output=True, text=True
        )
        return result.stdout.strip()

    git("init", "--initial-branch=main")
    git("config", "user.name", "Fixture")
    git("config", "user.email", "fixture@example.invalid")
    (tmp_path / "README.md").write_text("# Fixture\n", encoding="utf-8")
    git("add", "README.md")
    git("commit", "-m", "initial")
    return tmp_path, git, git("rev-parse", "HEAD")


@pytest.mark.parametrize(
    "paths,expected",
    [
        # Pure docs, brand assets, wiki images, templates, and non-app files skip heavy CI.
        (
            ["README.md", "CHANGELOG.md", "docs/README.md", "docs/game_launch_hooks.md"],
            {
                "full": False,
                "run_scoped": False,
                "run_i18n": False,
                "run_packaging": False,
                "run_wiki": False,
            },
        ),
        (
            [
                "docs/assets/brand/banner.png",
                "docs/assets/nexus/screenshots/01-mod-library.png",
                "docs/assets/nexus/description.bbcode",
                "docs/assets/dunamodmanager.png",
                "docs/wiki/images/dmm-activity-feed.png",
            ],
            {
                "full": False,
                "run_scoped": False,
                "run_i18n": False,
                "run_packaging": False,
                "run_wiki": False,
            },
        ),
        (
            [
                ".github/ISSUE_TEMPLATE/bug_report.yml",
                ".github/DISCUSSION_TEMPLATE/compatibility-testing.yml",
                ".github/pull_request_template.md",
                ".github/CODEOWNERS",
                ".github/dependabot.yml",
            ],
            {
                "full": False,
                "run_scoped": False,
                "run_i18n": False,
                "run_packaging": False,
                "run_wiki": False,
            },
        ),
        (
            [
                "Justfile",
                ".github/workflows/codeql-actions.yml",
                ".github/workflows/codeql-python.yml",
                ".github/workflows/compat-matrix.yml",
                ".github/workflows/docker.yml",
                ".github/workflows/i18n-dashboard.yml",
                ".github/workflows/i18n-pr-comment.yml",
                ".github/workflows/i18n-pr-impact.yml",
                ".github/workflows/i18n-review.yml",
                ".github/workflows/i18n-sync.yml",
                ".github/workflows/issue-template.yml",
                ".github/workflows/markdown.yml",
                ".github/workflows/pr-template.yml",
                ".github/workflows/pr-template-report.yml",
                ".github/workflows/qa-tools.yml",
                ".github/workflows/release.yml",
                ".github/workflows/security-audit.yml",
                ".github/workflows/wiki-sync.yml",
                "packaging/appimage/build.sh",
                "packaging/appimage/README.md",
                "docker/Dockerfile",
                ".dockerignore",
                "tests/docker/test_smoke_test_isolation.py",
                "scripts/docker_build.py",
                "scripts/tests/test_ci_contracts.py",
            ],
            {
                "full": False,
                "run_scoped": False,
                "run_i18n": False,
                "run_packaging": False,
                "run_wiki": False,
            },
        ),
        # The registry, locale companions, and generated page share the wiki validation job.
        (
            ["docs/terminology.yaml"],
            {
                "full": False,
                "run_scoped": False,
                "run_i18n": False,
                "run_packaging": False,
                "run_wiki": True,
            },
        ),
        (
            ["docs/terminology/de-DE.yaml"],
            {
                "full": False,
                "run_scoped": False,
                "run_i18n": False,
                "run_packaging": False,
                "run_wiki": True,
            },
        ),
        (
            ["docs/wiki/FAQ.md", "docs/wiki/images/shot.png"],
            {
                "full": False,
                "run_scoped": False,
                "run_i18n": False,
                "run_packaging": False,
                "run_wiki": True,
            },
        ),
        # Sidebar / Home wiki edits also run bundled wiki service tests inside scoped QA.
        (
            ["docs/wiki/_Sidebar.md"],
            {
                "full": False,
                "run_scoped": True,
                "run_i18n": False,
                "run_packaging": False,
                "run_wiki": False,
            },
        ),
        (
            ["docs/wiki/Home.md"],
            {
                "full": False,
                "run_scoped": True,
                "run_i18n": False,
                "run_packaging": False,
                "run_wiki": False,
            },
        ),
        (
            [
                "docs/wiki/locales/de-DE/Quickstart-Tutorial.md",
                "docs/wiki/locales/de-DE/manifest.json",
            ],
            {
                "full": False,
                "run_scoped": True,
                "run_i18n": False,
                "run_packaging": False,
                "run_wiki": False,
            },
        ),
        # Translation-only commits run the zero-apt i18n + lint_rules lane.
        (
            ["src/dunamodmanager/translations/en-US.json"],
            {
                "full": False,
                "run_scoped": False,
                "run_i18n": True,
                "run_packaging": False,
                "run_wiki": False,
            },
        ),
        (
            ["src/dunamodmanager/translations/.metadata/aliases.json"],
            {
                "full": False,
                "run_scoped": False,
                "run_i18n": True,
                "run_packaging": False,
                "run_wiki": False,
            },
        ),
        # Game plugin configs (alone or with translations / starter examples) run scoped QA without duplicating i18n.
        (
            ["src/dunamodmanager/configs/plugins/test_game/game.yaml"],
            {
                "full": False,
                "run_scoped": True,
                "run_i18n": False,
                "run_packaging": False,
                "run_wiki": False,
            },
        ),
        (
            [
                "src/dunamodmanager/configs/plugins/test_game/game.yaml",
                "src/dunamodmanager/configs/plugins/test_game/translations/en-US.json",
                "docs/examples/starter_plugin/tools.yaml.example",
            ],
            {
                "full": False,
                "run_scoped": True,
                "run_i18n": False,
                "run_packaging": False,
                "run_wiki": False,
            },
        ),
        # Packaging metadata & installer scripts run the lightweight packaging lane.
        (
            ["install.sh", "uninstall.sh", "share/com.github.dunarand.dunamodmanager.metainfo.xml"],
            {
                "full": False,
                "run_scoped": False,
                "run_i18n": False,
                "run_packaging": True,
                "run_wiki": False,
            },
        ),
        # Mixed narrow lanes (plugin + packaging) run both narrow lanes without full CI.
        (
            ["src/dunamodmanager/configs/plugins/test_game/game.yaml", "install.sh"],
            {
                "full": False,
                "run_scoped": True,
                "run_i18n": False,
                "run_packaging": True,
                "run_wiki": False,
            },
        ),
        # Mixed app code + plugin runs only full CI (no duplicate scoped/i18n/packaging runs).
        (
            [
                "src/dunamodmanager/core/app.py",
                "src/dunamodmanager/configs/plugins/test_game/game.yaml",
                "src/dunamodmanager/translations/en-US.json",
                "install.sh",
            ],
            {
                "full": True,
                "run_scoped": False,
                "run_i18n": False,
                "run_packaging": False,
                "run_wiki": False,
            },
        ),
        # Mixed app code + wiki page runs full CI AND parallel wiki link validation.
        (
            ["src/dunamodmanager/core/app.py", "docs/wiki/FAQ.md"],
            {
                "full": True,
                "run_scoped": False,
                "run_i18n": False,
                "run_packaging": False,
                "run_wiki": True,
            },
        ),
        # Critical files and unknown paths fail closed to full CI.
        (
            ["src/dunamodmanager/configs/settings.json"],
            {
                "full": True,
                "run_scoped": False,
                "run_i18n": False,
                "run_packaging": False,
                "run_wiki": False,
            },
        ),
        (
            [".github/workflows/ci.yml"],
            {
                "full": True,
                "run_scoped": False,
                "run_i18n": False,
                "run_packaging": False,
                "run_wiki": False,
            },
        ),
        (
            ["pyproject.toml"],
            {
                "full": True,
                "run_scoped": False,
                "run_i18n": False,
                "run_packaging": False,
                "run_wiki": False,
            },
        ),
        (
            ["scripts/ci_changes.py"],
            {
                "full": True,
                "run_scoped": False,
                "run_i18n": False,
                "run_packaging": False,
                "run_wiki": False,
            },
        ),
        (
            ["brand_new_unrecognized_dir/file.txt"],
            {
                "full": True,
                "run_scoped": False,
                "run_i18n": False,
                "run_packaging": False,
                "run_wiki": False,
            },
        ),
    ],
)
def test_path_classification_routes_to_expected_lanes(paths: list[str], expected: dict[str, bool]):
    plan = classify_paths(paths)
    assert {
        "full": plan.full,
        "run_scoped": plan.run_scoped,
        "run_i18n": plan.run_i18n,
        "run_packaging": plan.run_packaging,
        "run_wiki": plan.run_wiki,
    } == expected


def test_empty_diff_fails_closed_to_full_ci():
    plan = classify_paths([])
    assert plan.full is True
    assert not plan.run_scoped
    assert not plan.run_i18n


@pytest.mark.parametrize("event", ["workflow_call", "workflow_dispatch"])
def test_release_and_manual_events_always_run_full_ci(event: str):
    plan = compute_plan(event, explicit_paths=["README.md"])
    assert plan.full is True
    assert not plan.run_scoped
    assert not plan.run_wiki


def test_initial_push_zero_sha_and_missing_history_fail_closed(git_repo):
    root, _, head = git_repo

    zero_plan = compute_plan("push", before=ZERO_SHA, head=head, cwd=root)
    assert zero_plan.full is True

    missing_plan = compute_plan("pull_request", base="deadbeef" * 5, head=head, cwd=root)
    assert missing_plan.full is True


def test_git_diff_uses_no_renames_so_moving_python_to_markdown_runs_full_ci(git_repo):
    root, git, _ = git_repo
    code = root / "src/dunamodmanager/core/sample.py"
    code.parent.mkdir(parents=True, exist_ok=True)
    code.write_text("VALUE = 1\n", encoding="utf-8")
    git("add", "src/dunamodmanager/core/sample.py")
    git("commit", "-m", "add code")
    base = git("rev-parse", "HEAD")

    (root / "docs").mkdir(exist_ok=True)
    git("mv", "src/dunamodmanager/core/sample.py", "docs/README.md")
    git("commit", "-m", "move python file to docs")
    head = git("rev-parse", "HEAD")

    plan = compute_plan("pull_request", base=base, head=head, cwd=root)
    assert plan.full is True


def test_cli_writes_github_output_and_json(tmp_path: Path):
    paths_file = tmp_path / "paths.txt"
    paths_file.write_text(
        "src/dunamodmanager/configs/plugins/test_game/game.yaml\n", encoding="utf-8"
    )
    output_file = tmp_path / "github_output.txt"

    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--event",
            "pull_request",
            "--paths-file",
            str(paths_file),
            "--github-output",
            str(output_file),
            "--json",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    payload = json.loads(result.stdout)
    assert payload["full"] == "false"
    assert payload["plugins"] == "true"
    assert payload["run_scoped"] == "true"
    assert payload["run_i18n"] == "false"

    output_lines = dict(
        line.split("=", 1) for line in output_file.read_text(encoding="utf-8").splitlines()
    )
    assert output_lines["full"] == "false"
    assert output_lines["run_scoped"] == "true"
    assert output_lines["i18n_base_ref"] == "HEAD"
    assert json.loads(output_lines["python_matrix"]) == [
        {"python-version": "3.14", "qa-profile": "tests", "run-coverage": True},
    ]
    assert "\n" not in output_lines["reason"]


def test_python_matrix_runs_py315_only_outside_pull_requests():
    pr_plan = compute_plan("pull_request", explicit_paths=["src/dunamodmanager/app.py"])
    assert json.loads(pr_plan.python_matrix) == [
        {"python-version": "3.14", "qa-profile": "tests", "run-coverage": True},
    ]

    for event in ("push", "workflow_call", "workflow_dispatch"):
        plan = compute_plan(event, explicit_paths=["src/dunamodmanager/app.py"])
        assert json.loads(plan.python_matrix) == [
            {"python-version": "3.14", "qa-profile": "tests", "run-coverage": True},
            {"python-version": "3.15", "qa-profile": "tests", "run-coverage": False},
        ]


def test_tag_push_fails_closed_with_full_python_matrix(git_repo):
    root, _, head = git_repo
    plan = compute_plan("push", before=ZERO_SHA, head=head, ref="refs/tags/v1.0.0", cwd=root)
    assert plan.full is True
    assert json.loads(plan.python_matrix) == [
        {"python-version": "3.14", "qa-profile": "tests", "run-coverage": True},
        {"python-version": "3.15", "qa-profile": "tests", "run-coverage": False},
    ]


def test_i18n_base_ref_resolves_only_reachable_non_tag_commits(git_repo):
    root, git, base = git_repo
    (root / "README.md").write_text("# Updated\n", encoding="utf-8")
    git("commit", "-am", "update readme")
    head = git("rev-parse", "HEAD")
    git("tag", "-a", "v1.0.0", "-m", "v1.0.0")
    tag_object = git("rev-parse", "refs/tags/v1.0.0")

    assert compute_plan("pull_request", base=base, head=head, cwd=root).i18n_base_ref == base
    assert (
        compute_plan("pull_request", base="deadbeef" * 5, head=head, cwd=root).i18n_base_ref == head
    )
    assert (
        compute_plan("push", before=base, head=head, ref="refs/heads/main", cwd=root).i18n_base_ref
        == base
    )
    assert (
        compute_plan(
            "push", before=ZERO_SHA, head=head, ref="refs/heads/main", cwd=root
        ).i18n_base_ref
        == head
    )
    assert (
        compute_plan(
            "push", before="deadbeef" * 5, head=head, ref="refs/heads/main", cwd=root
        ).i18n_base_ref
        == head
    )
    assert (
        compute_plan(
            "push", before=tag_object, head=head, ref="refs/tags/v1.0.0", cwd=root
        ).i18n_base_ref
        == head
    )
    assert compute_plan("workflow_call", head=head, cwd=root).i18n_base_ref == head
