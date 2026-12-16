"""Exercise template enforcement against incomplete and edited submissions."""

import json
import subprocess
import sys
from pathlib import Path

import check_submission_template as checker
import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]


def issue_body(name):
    form = yaml.safe_load((ROOT / f".github/ISSUE_TEMPLATE/{name}.yml").read_text())
    fields = []
    for field in form["body"]:
        if field["type"] == "markdown":
            continue
        attributes = field["attributes"]
        answer = "A concrete synthetic test report."
        if field["type"] == "checkboxes":
            answer = "\n".join(f"- [x] {option['label']}" for option in attributes["options"])
        elif field["type"] == "dropdown":
            answer = attributes["options"][0]
        fields.append(f"### {attributes['label']}\n\n{answer}")
    return "\n\n".join(fields)


def pr_body():
    body = (ROOT / ".github/pull_request_template.md").read_text()
    body = body.replace("## Description", "## Description\n\nFix a reproducible synthetic failure.")
    body = body.replace("- Fixes #", "None; standalone maintenance.")
    body = body.replace("- [ ] Tests or CI improvements", "- [x] Tests or CI improvements")
    body = body.replace("- [ ] Changes adhere", "- [x] Changes adhere")
    return body.replace("- [ ] This PR leaves", "- [x] This PR leaves")


@pytest.mark.parametrize(
    "name", ["bug_report", "feature_request", "game_plugin_bug", "game_request"]
)
def test_completed_issue_forms_pass(name):
    assert checker.issue_errors(issue_body(name)) == []


@pytest.mark.parametrize("body", ["", "<!-- required content -->", "Free-form bypass report"])
def test_issue_requires_a_recognizable_form(body):
    assert checker.issue_errors(body)


@pytest.mark.parametrize("answer", ["", "_No response_", "<!-- hidden answer -->", "TODO"])
def test_issue_rejects_empty_required_answer(answer):
    body = issue_body("feature_request").replace(
        "### Proposed Solution & Desired Behavior\n\nA concrete synthetic test report.",
        f"### Proposed Solution & Desired Behavior\n\n{answer}",
    )
    assert any("Proposed Solution" in error for error in checker.issue_errors(body))


def test_issue_requires_checked_preflight_and_valid_dropdown():
    body = issue_body("feature_request").replace("- [x]", "- [ ]")
    body = body.replace("GUI (Libadwaita / GTK4 Interface)", "Invented choice")
    errors = checker.issue_errors(body)
    assert any("required check" in error for error in errors)
    assert any("listed option" in error for error in errors)


def test_optional_issue_answers_can_be_missing():
    body = issue_body("feature_request")
    body = body[: body.index("### Alternative Solutions Considered")]
    assert checker.issue_errors(body) == []


def test_heading_in_code_does_not_supply_a_required_section():
    body = issue_body("feature_request")
    body = body.replace(
        "### Proposed Solution & Desired Behavior", "```\n### Proposed Solution & Desired Behavior"
    )
    body = body.replace(
        "### Alternative Solutions Considered", "```\n### Alternative Solutions Considered"
    )
    assert checker.issue_errors(body)


def test_pr_accepts_conditional_checklists_left_unchecked():
    assert checker.pr_errors(pr_body()) == []


def test_unfilled_pr_template_is_rejected():
    errors = checker.pr_errors((ROOT / ".github/pull_request_template.md").read_text())
    assert any("Description" in error for error in errors)
    assert any("Related Issues" in error for error in errors)
    assert any("Type of Change" in error for error in errors)
    assert any("universal check" in error for error in errors)


def test_pr_rejects_unlisted_change_type_and_missing_universal_check():
    body = pr_body().replace("- [x] Tests or CI improvements", "- [x] Invented category")
    body = body.replace("- [x] Changes adhere", "- [ ] Changes adhere")
    errors = checker.pr_errors(body)
    assert any("Type of Change" in error for error in errors)
    assert any("Changes adhere" in error for error in errors)


def test_fenced_and_commented_checkboxes_do_not_count():
    assert checker.checkboxes("```\n- [x] Fake attestation\n```\n<!-- - [x] Hidden -->") == {}


def test_pr_status_targets_head_commit(monkeypatch):
    calls = []
    monkeypatch.setattr(checker, "github_request", lambda *args: calls.append(args))
    monkeypatch.setenv("GITHUB_RUN_ID", "42")
    event = {
        "repository": {"full_name": "example/project"},
        "pull_request": {"head": {"sha": "abc"}},
    }
    checker.report(event, "pr", ["Missing required fields"])
    checker.report(event, "pr", [])
    assert [call[0] for call in calls] == ["repos/example/project/statuses/abc"] * 2
    assert [call[1]["state"] for call in calls] == ["failure", "success"]


def test_issue_feedback_updates_only_own_comment_and_resolves(monkeypatch):
    calls = []
    comments = [
        {"id": 1, "user": {"login": "contributor"}, "body": checker.MARKER},
        {"id": 2, "user": {"login": "github-actions[bot]"}, "body": checker.MARKER},
    ]

    def request(route, data=None, method=None):
        calls.append((route, data, method))
        return comments if data is None else {}

    monkeypatch.setattr(checker, "github_request", request)
    event = {"repository": {"full_name": "example/project"}, "issue": {"number": 3}}
    checker.report(event, "issue", [])
    assert calls[-1][0] == "repos/example/project/issues/comments/2"
    assert calls[-1][2] == "PATCH"
    assert "complete" in calls[-1][1]["body"]


def test_valid_issue_does_not_create_feedback(monkeypatch):
    calls = []
    monkeypatch.setattr(checker, "github_request", lambda *args: calls.append(args) or [])
    checker.report(
        {"repository": {"full_name": "example/project"}, "issue": {"number": 3}}, "issue", []
    )
    assert len(calls) == 1


def test_invalid_issue_feedback_finds_existing_comment_on_later_page(monkeypatch):
    calls = []
    unrelated = {"user": {"login": "contributor"}, "body": "Discussion"}

    def request(route, data=None, method=None):
        calls.append((route, data, method))
        if "&page=1" in route:
            return [unrelated] * 100
        if "&page=2" in route:
            return [{"id": 7, "user": {"login": "github-actions[bot]"}, "body": checker.MARKER}]
        return {}

    monkeypatch.setattr(checker, "github_request", request)
    event = {"repository": {"full_name": "example/project"}, "issue": {"number": 3}}
    checker.report(event, "issue", ["Fill required field."])
    assert len(calls) == 3
    assert calls[-1][0].endswith("/comments/7")
    assert calls[-1][2] == "PATCH"
    assert "Fill required field." in calls[-1][1]["body"]


def test_invalid_issue_creates_feedback_and_does_not_close_issue(monkeypatch):
    calls = []

    def request(route, data=None, method=None):
        calls.append((route, data, method))
        return [] if data is None else {}

    monkeypatch.setattr(checker, "github_request", request)
    event = {"repository": {"full_name": "example/project"}, "issue": {"number": 3}}
    checker.report(event, "issue", ["Missing answer."])
    assert calls[-1][0] == "repos/example/project/issues/3/comments"
    assert set(calls[-1][1]) == {"body"}
    assert checker.MARKER in calls[-1][1]["body"]


def test_api_failure_is_not_reported_as_success(monkeypatch):
    def unavailable(*args):
        raise OSError("Network unavailable")

    monkeypatch.setattr(checker, "github_request", unavailable)
    event = {"repository": {"full_name": "example/project"}, "issue": {"number": 3}}
    with pytest.raises(OSError, match="Network unavailable"):
        checker.report(event, "issue", ["Missing answer."])


def test_main_validates_current_body_instead_of_stale_event(monkeypatch, tmp_path):
    event = tmp_path / "event.json"
    event.write_text(
        json.dumps(
            {"repository": {"full_name": "example/project"}, "issue": {"number": 3, "body": None}}
        )
    )
    monkeypatch.setattr(
        sys, "argv", ["check", "--kind", "issue", "--event", str(event), "--report-github"]
    )
    monkeypatch.setattr(
        checker,
        "github_request",
        lambda route: {"number": 3, "body": issue_body("feature_request")},
    )
    reports = []
    monkeypatch.setattr(checker, "report", lambda *args: reports.append(args))
    assert checker.main() == 0
    assert reports[-1][2] == []


def test_cli_fails_for_null_body_without_network(tmp_path):
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"issue": {"body": None}}))
    result = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts/check_submission_template.py"),
            "--kind",
            "issue",
            "--event",
            str(event),
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1
    assert "issue forms" in result.stdout


@pytest.mark.parametrize(
    "name,trigger", [("issue-template", "issues"), ("pr-template", "pull_request_target")]
)
def test_workflows_run_only_trusted_code(name, trigger):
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
    assert "--report-github" in steps[-1]["run"]
