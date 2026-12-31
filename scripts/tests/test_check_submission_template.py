"""Exercise minimal submission checks and recoverable GitHub feedback."""

import io
import json
import subprocess
import sys
from pathlib import Path
from urllib.error import HTTPError

import check_submission_template as checker
import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
ISSUE = "## Summary\nExport fails.\n## Details\nExporting an empty profile raises an error."
PR = "## Summary\nHandle empty profiles.\n## Validation\nFocused export tests passed."


def event(kind="issue", labels=()):
    submission = {
        "number": 3,
        "body": ISSUE if kind == "issue" else PR,
        "labels": [{"name": label} for label in labels],
        "head": {"sha": "abc"},
        "draft": False,
    }
    return {
        "repository": {"full_name": "example/project"},
        "issue" if kind == "issue" else "pull_request": submission,
    }


@pytest.mark.parametrize(
    "name", ["bug_report", "feature_request", "game_plugin_bug", "game_request"]
)
def test_form_requires_only_minimal_report(name):
    form = yaml.safe_load((ROOT / f".github/ISSUE_TEMPLATE/{name}.yml").read_text())
    # Submit only required answers, as GitHub renders the form.
    answers = {"summary": "An operation fails.", "details": "It fails after selecting export."}
    body = []
    for field in form["body"]:
        if field.get("validations", {}).get("required"):
            body.append(f"### {field['attributes']['label']}\n\n{answers[field['id']]}")
    assert checker.issue_errors("\n\n".join(body)) == []


@pytest.mark.parametrize("validator", [checker.issue_errors, checker.pr_errors])
@pytest.mark.parametrize("body", ["", "<!-- hidden answer -->", "Broken", "## Summary\nTODO"])
def test_incomplete_submissions_need_more_information(validator, body):
    assert validator(body)


@pytest.mark.parametrize("answer", ["", "_No response_", "<!-- hidden -->", "TODO", "N/A", "..."])
@pytest.mark.parametrize(
    "validator,heading", [(checker.issue_errors, "Details"), (checker.pr_errors, "Validation")]
)
def test_placeholder_answers_do_not_pass(validator, heading, answer):
    assert validator(f"## Summary\nExport fails.\n## {heading}\n{answer}")


@pytest.mark.parametrize("level", ["#", "##", "###", "####", "#####", "######"])
def test_heading_level_and_capitalization_do_not_matter(level):
    assert (
        checker.issue_errors(
            f"{level} SUMMARY\nExport fails.\n{level} details\nAfter selecting export."
        )
        == []
    )


def test_missing_environment_and_unknown_reproduction_steps_are_allowed():
    assert (
        checker.issue_errors(
            "## Summary\nAn intermittent crash.\n## Details\nIt closed during deployment; I cannot reproduce it yet."
        )
        == []
    )


@pytest.mark.parametrize(
    "summary,details",
    [
        ("Bug Description", "Steps to Reproduce"),
        ("Problem Statement / Motivation", "Proposed Solution & Desired Behavior"),
        ("Issue Description / Needed Rule Change", "Expected vs Actual Behavior"),
        ("Game Name", "Nexus Mods URL / Domain Slug"),
    ],
)
def test_existing_issue_reports_need_no_migration(summary, details):
    assert (
        checker.issue_errors(
            f"### {summary}\nA synthetic report.\n### {details}\nSupporting evidence."
        )
        == []
    )


def test_pr_needs_only_summary_and_validation():
    template = (ROOT / ".github/pull_request_template.md").read_text()
    assert checker.pr_errors(template)
    assert checker.pr_errors(PR) == []
    assert (
        checker.pr_errors(
            "## Description\nClarify export docs.\n## Testing\nNot run: documentation only."
        )
        == []
    )


@pytest.mark.parametrize("fence", ["```", "~~~"])
def test_headings_inside_code_do_not_supply_required_answers(fence):
    assert checker.issue_errors(
        f"## Summary\nExport fails.\n{fence}\n## Details\nFake section\n{fence}"
    )
    assert checker.issue_errors(f"{ISSUE}\n{fence}\n## Something else\ntraceback\n{fence}") == []


class FakeGitHub:
    """Track label/comment outcomes across repeated workflow runs without network access."""

    def __init__(self):
        self.calls = []
        self.labels = {"bug"}
        self.repository_label_exists = False
        self.comments = [{"id": 1, "user": {"login": "contributor"}, "body": checker.MARKER}]
        self.states = []

    def request(self, route, data=None, method=None):
        self.calls.append((route, data, method))
        if route == "repos/example/project/labels/needs-info":
            if not self.repository_label_exists:
                raise HTTPError(route, 404, "Not Found", {}, None)
            return {"name": checker.NEEDS_INFO}
        if route == "repos/example/project/labels":
            self.repository_label_exists = True
        elif route.endswith("/labels"):
            assert set(data) == {"labels"}
            self.labels.update(data["labels"])
        elif route.endswith("/labels/needs-info") and method == "DELETE":
            self.labels.remove(checker.NEEDS_INFO)
        elif "/comments?" in route:
            return self.comments
        elif "/issues/comments/" in route:
            assert method == "PATCH"
            next(c for c in self.comments if c["id"] == int(route.rsplit("/", 1)[1]))["body"] = (
                data["body"]
            )
        elif route.endswith("/comments"):
            self.comments.append({"id": 2, "user": {"login": "github-actions[bot]"}, **data})
        elif "/statuses/" in route:
            assert route.endswith("/abc")
            self.states.append(data["state"])
        else:
            raise AssertionError(f"Unexpected GitHub mutation: {route}")
        return {}

    def snapshot(self, kind):
        return event(kind, self.labels)


@pytest.mark.parametrize("kind", ["issue", "pr"])
def test_incomplete_then_edited_submission_clears_label_and_reuses_comment(monkeypatch, kind):
    api = FakeGitHub()
    monkeypatch.setattr(checker, "github_request", api.request)
    monkeypatch.setenv("GITHUB_RUN_ID", "42")
    checker.report(api.snapshot(kind), kind, ["Add details."])
    assert api.labels == {"bug", checker.NEEDS_INFO}
    assert len(api.comments) == 2
    assert "Add details." in api.comments[-1]["body"]
    first_calls = len(api.calls)
    checker.report(api.snapshot(kind), kind, ["Add details."])
    # Repeated runs neither repost identical comments nor rewrite labels.
    assert not any(data for route, data, _ in api.calls[first_calls:] if "/statuses/" not in route)
    checker.report(api.snapshot(kind), kind, [])
    assert api.labels == {"bug"}
    assert len(api.comments) == 2
    assert "cleared" in api.comments[-1]["body"]
    assert api.comments[0]["body"] == checker.MARKER
    if kind == "pr":
        assert api.states == ["failure", "failure", "success"]


@pytest.mark.parametrize("kind", ["issue", "pr"])
def test_valid_submission_creates_no_comment_or_label(monkeypatch, kind):
    api = FakeGitHub()
    monkeypatch.setattr(checker, "github_request", api.request)
    monkeypatch.setenv("GITHUB_RUN_ID", "42")
    checker.report(api.snapshot(kind), kind, [])
    assert api.labels == {"bug"}
    assert len(api.comments) == 1
    assert not api.repository_label_exists


def test_feedback_finds_existing_comment_on_later_page(monkeypatch):
    calls = []

    def request(route, data=None, method=None):
        calls.append((route, data, method))
        if "&page=1" in route:
            return [{"user": {"login": "contributor"}, "body": "Discussion"}] * 100
        if "&page=2" in route:
            return [{"id": 7, "user": {"login": "github-actions[bot]"}, "body": checker.MARKER}]
        return {}

    monkeypatch.setattr(checker, "github_request", request)
    checker.report(event(labels=[checker.NEEDS_INFO]), "issue", ["Add details."])
    assert calls[-1][0].endswith("/comments/7")
    assert calls[-1][2] == "PATCH"


@pytest.mark.parametrize("code", [403, 500])
def test_label_failure_is_not_reported_as_success(monkeypatch, code):
    def unavailable(*args, **kwargs):
        raise HTTPError("https://api.github.com", code, "Unavailable", {}, None)

    monkeypatch.setattr(checker, "github_request", unavailable)
    with pytest.raises(HTTPError) as error:
        checker.report(event(), "issue", ["Missing answer."])
    assert error.value.code == code


def test_network_failure_propagates(monkeypatch):
    def unavailable(*args, **kwargs):
        raise OSError("Network unavailable")

    monkeypatch.setattr(checker, "github_request", unavailable)
    with pytest.raises(OSError, match="Network unavailable"):
        checker.report(event(), "issue", ["Missing answer."])


def test_concurrent_label_creation_verifies_label_before_applying(monkeypatch):
    calls = []

    def request(route, data=None, method=None):
        calls.append((route, data, method))
        if len(calls) == 1:
            raise HTTPError(route, 404, "Not Found", {}, None)
        if len(calls) == 2:
            raise HTTPError(route, 422, "Already exists", {}, None)
        return {}

    monkeypatch.setattr(checker, "github_request", request)
    checker.update_label("example/project", {"number": 3}, True)
    assert calls[2][0].endswith("/labels/needs-info")
    assert calls[3][1] == {"labels": [checker.NEEDS_INFO]}


def test_concurrent_label_removal_is_harmless(monkeypatch):
    calls = []

    def missing(*args, **kwargs):
        calls.append((args, kwargs))
        raise HTTPError("https://api.github.com", 404, "Already removed", {}, None)

    monkeypatch.setattr(checker, "github_request", missing)
    checker.update_label(
        "example/project", {"number": 3, "labels": [{"name": checker.NEEDS_INFO}]}, False
    )
    assert calls == [(("repos/example/project/issues/3/labels/needs-info",), {"method": "DELETE"})]


@pytest.mark.parametrize(
    "payload,expected", [(b"", None), (b'{"name": "needs-info"}', {"name": "needs-info"})]
)
def test_api_handles_empty_delete_response_and_json(monkeypatch, payload, expected):
    monkeypatch.setenv("GH_TOKEN", "synthetic-token")
    monkeypatch.setattr(checker, "urlopen", lambda *args, **kwargs: io.BytesIO(payload))
    assert (
        checker.github_request("repos/example/project/labels/needs-info", method="DELETE")
        == expected
    )


@pytest.mark.parametrize("kind", ["issue", "pr"])
def test_main_validates_current_body_instead_of_stale_event(monkeypatch, tmp_path, kind):
    source = event(kind)
    key = "issue" if kind == "issue" else "pull_request"
    source[key]["body"] = None
    path = tmp_path / "event.json"
    path.write_text(json.dumps(source))
    monkeypatch.setattr(
        sys, "argv", ["check", "--kind", kind, "--event", str(path), "--report-github"]
    )
    monkeypatch.setattr(checker, "github_request", lambda route: event(kind)[key])
    reports = []
    monkeypatch.setattr(checker, "report", lambda *args: reports.append(args))
    assert checker.main() == 0
    assert reports[-1][2] == []


def test_cli_fails_for_null_body_without_network(tmp_path):
    path = tmp_path / "event.json"
    path.write_text(json.dumps({"issue": {"body": None}}))
    result = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts/check_submission_template.py"),
            "--kind",
            "issue",
            "--event",
            str(path),
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1
    assert "Summary" in result.stdout and "Details" in result.stdout


@pytest.mark.parametrize(
    "name,trigger", [("issue-template", "issues"), ("pr-template", "pull_request")]
)
def test_workflows_run_only_trusted_code_with_feedback_permissions(name, trigger):
    workflow = yaml.load(
        (ROOT / f".github/workflows/{name}.yml").read_text(), Loader=yaml.BaseLoader
    )
    assert "edited" in workflow["on"][trigger]["types"]
    steps = workflow["jobs"]["validate"]["steps"]
    checkout = steps[0]["with"]
    assert checkout["persist-credentials"] == "false"
    assert checkout["ref"] == (
        "${{ github.event.pull_request.base.sha }}"
        if name == "pr-template"
        else "${{ github.sha }}"
    )
    for step in steps:
        assert "${{ github.event" not in step.get("run", "")
    if name == "issue-template":
        assert workflow["permissions"]["issues"] == "write"
        assert workflow["concurrency"]["cancel-in-progress"] == "false"
        assert (
            workflow["jobs"]["validate"]["if"]
            == "github.event.action != 'edited' || contains(github.event.issue.labels.*.name, 'needs-info')"
        )
        assert not any("PyYAML" in step.get("run", "") for step in steps)
        assert "--report-github" in steps[-1]["run"]
    else:
        assert "synchronize" in workflow["on"][trigger]["types"]
        assert workflow["permissions"] == {"contents": "read"}
        assert "pull_request_target" not in workflow["on"]
        assert "--report-github" not in steps[-1]["run"]


def test_pr_template_report_workflow_runs_only_trusted_code_with_write_permissions():
    workflow = yaml.load(
        (ROOT / ".github/workflows/pr-template-report.yml").read_text(), Loader=yaml.BaseLoader
    )
    assert workflow["on"]["workflow_run"]["workflows"] == ["Pull Request Template"]
    assert workflow["on"]["workflow_run"]["types"] == ["completed"]
    assert workflow["permissions"]["actions"] == "read"
    assert workflow["permissions"]["issues"] == "write"
    assert workflow["permissions"]["statuses"] == "write"
    steps = workflow["jobs"]["report"]["steps"]
    checkout = steps[0]["with"]
    assert checkout["persist-credentials"] == "false"
    assert checkout["ref"] == "${{ github.sha }}"
    for step in steps:
        assert "${{ github.event" not in step.get("run", "")
    assert "--report-github" in steps[-1]["run"]
