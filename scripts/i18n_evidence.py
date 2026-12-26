"""Recover exact translation baselines from merged PRs, including squash merges.

Run on a trusted main checkout. Only read blobs from contributor revisions. Never
attribute the current English catalog to an older submission.
"""

from __future__ import annotations

import json
import subprocess
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

if __package__:
    from . import i18n
    from . import i18n_freshness as freshness
    from . import i18n_sync as sync
else:
    import i18n
    import i18n_freshness as freshness
    import i18n_sync as sync


def git(*args: str) -> str:
    return subprocess.run(["git", *args], capture_output=True, text=True, check=True).stdout.strip()


def reviewed_revisions(commit: str) -> tuple[str, str] | None:
    """Reject ambiguous attribution, force-updated heads and merged-in source edits."""
    result = subprocess.run(
        ["gh", "api", f"repos/{{owner}}/{{repo}}/commits/{commit}/pulls"],
        check=True,
        capture_output=True,
        text=True,
    )
    merged = [
        pr
        for pr in json.loads(result.stdout)
        if pr["merged_at"] and pr["base"]["ref"] == "main" and pr["merge_commit_sha"] == commit
    ]
    if len(merged) != 1:
        return None
    pr = merged[0]
    if pr["head"]["ref"] == "chore/i18n-sync":
        return None
    head = pr["head"]["sha"]
    git("fetch", "--no-tags", "origin", f"refs/pull/{int(pr['number'])}/head")
    if git("rev-parse", "FETCH_HEAD") != head:
        return None
    bases = git("merge-base", "--all", f"{commit}^1", head).splitlines()
    if len(bases) != 1 or git("rev-list", "--merges", f"{bases[0]}..{head}"):
        return None
    return bases[0], head


def catalog(revision: str, path: Path) -> dict[str, Any]:
    rel = path.relative_to(i18n.ROOT).as_posix()
    if not git("ls-tree", revision, "--", rel):
        return {}
    data = json.loads(
        git("show", f"{revision}:{rel}"), object_pairs_hook=i18n.unique_catalog_object
    )
    return dict(i18n.flatten_catalog(data))


def collect(output: Path) -> None:
    checkpoint = sync.load_checkpoint(sync.checkpoint_path(i18n.DEFAULT_CATALOG))
    revision = checkpoint.last_synced_revision
    if not revision:
        # Bootstrap must never approve existing translations.
        return
    masters = {path.parent: path for path in i18n.read_catalog_paths(None)}
    pending: dict[tuple[str, str, str], freshness.ReviewApproval] = {}
    commits = git(
        "rev-list",
        "--first-parent",
        "--reverse",
        f"{revision}..HEAD",
        "--",
        "src/dunamodmanager/translations",
        "src/dunamodmanager/configs/plugins",
    ).splitlines()
    for commit in commits:
        changes = git("diff", "--no-renames", "--name-only", "-z", f"{commit}^1", commit).split(
            "\0"
        )
        paths = [
            i18n.ROOT / name
            for name in changes
            if name.endswith(".json")
            and (i18n.ROOT / name).parent in masters
            and Path(name).name != "en-US.json"
        ]
        if not paths:
            continue
        pair = reviewed_revisions(commit)
        for path in paths:
            master = masters[path.parent]
            owner = i18n.catalog_owner(master)
            before = catalog(f"{commit}^1", path)
            landed = catalog(commit, path)
            changed = {
                key for key in before.keys() | landed.keys() if before.get(key) != landed.get(key)
            }
            for key in changed:
                pending.pop((path.stem, owner, key), None)
            if pair is None:
                continue
            base, head = pair
            english = catalog(base, master)
            if english != catalog(head, master):
                continue
            submitted = catalog(head, path)
            for approval in freshness.approvals_from_translation_diff(
                owner,
                base_english=english,
                base_locale=catalog(base, path),
                submitted_locale=submitted,
            ):
                if approval.key in changed and landed.get(approval.key) == submitted[approval.key]:
                    pending[path.stem, owner, approval.key] = approval
    by_locale: dict[str, list[freshness.ReviewApproval]] = defaultdict(list)
    for (locale, _, _), approval in pending.items():
        by_locale[freshness.validate_locale_code(locale)].append(approval)
    for locale, approvals in by_locale.items():
        freshness.save_review_evidence(
            output / f"{locale}.json", locale=locale, approvals=approvals
        )


if __name__ == "__main__":
    collect(Path(sys.argv[1]))
