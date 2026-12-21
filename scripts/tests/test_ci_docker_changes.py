"""Exercise Docker QA routing against real Git push and PR comparisons."""

from __future__ import annotations

import subprocess
import sys
from fnmatch import fnmatchcase
from pathlib import Path

import pytest
import yaml

from scripts.ci_changes import ZERO_SHA
from scripts.ci_docker_changes import image_suite

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def repository(tmp_path):
    def git(*args):
        return subprocess.run(
            ["git", *args], cwd=tmp_path, check=True, capture_output=True, text=True
        ).stdout.strip()

    git("init", "--initial-branch=main")
    git("config", "user.name", "Fixture")
    git("config", "user.email", "fixture@example.invalid")
    git("config", "commit.gpgsign", "false")
    (tmp_path / "README.md").write_text("base")
    git("add", "README.md")
    git("commit", "-m", "base")
    return tmp_path, git, git("rev-parse", "HEAD")


@pytest.mark.parametrize(
    "paths,expected",
    [
        (["src/dunamodmanager/gui/window.py"], "smoke"),
        (["src/dunamodmanager/core/service.py", "README.md"], "smoke"),
        (["src/dunamodmanager/core/dev/fake_api.py"], "full"),
        (["docker/Dockerfile"], "full"),
        ([".dockerignore"], "full"),
        (["pyproject.toml"], "full"),
        (["uv.lock"], "full"),
        ([".python-version"], "full"),
        (["scripts/docker_build.py"], "full"),
        (["scripts/ci_changes.py"], "full"),
        (["scripts/ci_docker_changes.py"], "full"),
        (["scripts/qa.py"], "full"),
        (["scripts/test_display.py"], "full"),
        (["scripts/pytest_xvfb.py"], "full"),
        (["tests/conftest.py"], "full"),
        (["tests/docker/test_image.py"], "full"),
        (["Justfile"], "full"),
        ([".github/workflows/docker.yml"], "full"),
        ([".github/workflows/release.yml"], "full"),
        (["src/dunamodmanager/gui/window.py", "uv.lock"], "full"),
        (["src/dunamodmanager/translations/en-US.json"], "none"),
        (["src/dunamodmanager/configs/plugins/test_game.yaml"], "none"),
        (["README.md"], "none"),
    ],
)
def test_changed_paths_select_suites_for_push_and_pr(repository, paths, expected):
    root, git, base = repository
    for path in paths:
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("changed")
    git("add", *paths)
    git("commit", "-m", "change")
    head = git("rev-parse", "HEAD")
    assert image_suite("push", before=base, head=head, cwd=root) == expected
    pr_expected = "none" if expected == "smoke" else expected
    assert image_suite("pull_request", base=base, head=head, cwd=root) == pr_expected
    if expected != "none":
        workflow = yaml.safe_load((ROOT / ".github/workflows/docker.yml").read_text())
        events = workflow.get("on", workflow.get(True))
        for event in ("push", "pull_request"):
            assert any(
                fnmatchcase(path, pattern)
                for path in paths
                for pattern in events[event]["paths"]
                if not pattern.startswith("!")
            ), paths


@pytest.mark.parametrize("event", ["schedule", "workflow_dispatch", "workflow_call", "unknown"])
def test_unconditional_events_require_full_suite(event):
    assert image_suite(event) == "full"


def test_tags_and_missing_history_require_full_suite(repository):
    root, _, base = repository
    assert image_suite("push", ref="refs/tags/v1.2.3", cwd=root) == "full"
    assert image_suite("push", before=ZERO_SHA, cwd=root) == "full"
    assert image_suite("push", before="unavailable", cwd=root) == "full"
    assert image_suite("pull_request", cwd=root) == "full"
    assert image_suite("push", before=base, head=base, cwd=root) == "full"
    assert image_suite("push", before=base, cwd=root / "missing") == "full"


def test_cli_writes_github_output(tmp_path):
    output = tmp_path / "output"
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "scripts.ci_docker_changes",
            "--event",
            "schedule",
            "--github-output",
            str(output),
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert output.read_text() == "image_suite=full\n"
