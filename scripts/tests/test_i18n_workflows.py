"""Behavioral checks for the translation CI trust boundary."""

import json
import subprocess

import pytest

from scripts import i18n_comment as comments
from scripts.i18n_tools import catalog as catalogs
from scripts.i18n_tools import evidence


@pytest.mark.parametrize("condition", ["valid", "ambiguous", "stale", "cancelled", "wrong_pr"])
def test_impact_comment_uses_only_verified_live_head(monkeypatch, condition):
    monkeypatch.setenv("GITHUB_SERVER_URL", "https://example.invalid")
    monkeypatch.setenv("GITHUB_REPOSITORY", "example/repo")
    source = {"owner": {"login": "fork"}, "id": 11}
    run = dict(
        head_repository=source,
        head_branch="topic",
        head_sha="123",
        id=100,
        pull_requests=[],
        event="pull_request",
        conclusion="failure",
    )
    pr = {"number": 9, "head": {"repo": source, "sha": "123", "ref": "topic"}}
    pulls = [pr]
    if condition == "ambiguous":
        pulls.append({**pr, "number": 10})
    elif condition == "stale":
        run["head_sha"] = "456"
    elif condition == "cancelled":
        run["conclusion"] = "cancelled"
    elif condition == "wrong_pr":
        run["pull_requests"] = [{"number": 10}]
    posted = []

    def call(args, **kwargs):
        if "--slurp" in args:
            records = (
                pulls
                if "pulls?" in args[-1]
                else [
                    {"user": {"login": "fork"}, "id": 3, "body": comments.MARKER},
                    {"user": {"login": "github-actions[bot]"}, "id": 4, "body": comments.MARKER},
                ]
            )
            return subprocess.CompletedProcess(
                args, 0, stdout=json.dumps([[item] for item in records])
            )
        posted.append(args)

    monkeypatch.setattr(comments.subprocess, "run", call)
    comments.publish(run)
    if condition == "valid":
        assert len(posted) == 1
        assert posted[0][-3].endswith("issues/comments/4")
        assert "actions/runs/100" in posted[0][-1]
    else:
        assert posted == []


def test_merged_translation_carries_original_baseline_across_squash(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    git = evidence.git
    git("init", "--initial-branch=main")
    git("config", "commit.gpgsign", "false")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.invalid")
    master = tmp_path / "src/dunamodmanager/translations/en-US.json"
    master.parent.mkdir(parents=True)
    locale = master.with_name("de-DE.json")

    def commit(path, text):
        path.write_text(json.dumps({"key": text}))
        git("add", ".")
        git("commit", "-m", "update")
        return git("rev-parse", "HEAD")

    base = commit(master, "before")
    git("checkout", "-b", "translation")
    head = commit(locale, "translation")
    git("checkout", "main")
    commit(master, "after")
    git("merge", "--squash", "translation")
    landed = commit(locale, "translation")
    monkeypatch.setattr(catalogs, "ROOT", tmp_path)
    monkeypatch.setattr(catalogs, "read_catalog_paths", lambda _: (master,))
    monkeypatch.setattr(
        evidence.sync,
        "load_checkpoint",
        lambda _: evidence.sync.SyncCheckpoint(last_synced_revision=base),
    )
    git("remote", "add", "origin", str(tmp_path))
    git("update-ref", "refs/pull/9/head", head)
    run = subprocess.run

    def with_github(args, **kwargs):
        if args[0] != "gh":
            return run(args, **kwargs)
        merged = {
            "number": 9,
            "base": {"ref": "main"},
            "head": {"ref": "translation", "sha": head},
            "merged_at": "2026-12-26T00:00:00Z",
            "merge_commit_sha": landed,
        }
        return subprocess.CompletedProcess(args, 0, stdout=json.dumps([merged]))

    monkeypatch.setattr(evidence.subprocess, "run", with_github)
    evidence.collect(tmp_path / "out")
    _, approvals = evidence.freshness.load_review_evidence(tmp_path / "out/de-DE.json")
    assert [a.reviewed_english for a in approvals] == ["before"]
    commit(locale, "unreviewed")
    commit(locale, "translation")
    evidence.collect(tmp_path / "again")
    assert not (tmp_path / "again/de-DE.json").exists()
