"""Behavioral and contract tests for GitHub Wiki synchronization."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

from scripts.i18n_tools.terminology import load_registry, render_glossary, sync_glossaries
from scripts.sync_wiki import main, rewrite_markdown_for_wiki, sync_wiki_directory

ROOT = Path(__file__).resolve().parents[2]


def test_published_glossary_matches_registry() -> None:
    docs = ROOT / "docs"
    published = (docs / "wiki" / "Glossary.md").read_text(encoding="utf-8")
    assert published == render_glossary(load_registry(docs)), (
        "Run python scripts/terminology.py --write"
    )
    stale, _stale_guidance = sync_glossaries(docs, write=False)
    assert not stale, (
        f"Stale generated glossaries: {stale}. Run python scripts/terminology.py --write"
    )


def _seed_source_wiki(source_dir: Path) -> None:
    (source_dir / "images").mkdir(parents=True)
    (source_dir / "images" / "demo.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    (source_dir / "Home.md").write_text(
        "\n".join(
            [
                "# Home",
                "",
                "![Demo screenshot](images/demo.png)",
                '![Relative shot](./images/demo.png "Demo Title")',
                "Read [Guide](Guide.md) or [Section](./Guide.md#install-steps).",
                "Inline code label [`Guide.md`](Guide.md) still rewrites its target.",
                "External [Repo](https://example.invalid/repo/blob/main/README.md) stays unchanged.",
                "Anchor [Local](#overview) and missing [Ghost](Missing.md) stay unchanged.",
                "Inline code `[Guide](Guide.md)` and `![Demo](images/demo.png)` stay unchanged.",
                "",
                "```markdown",
                "[Guide](Guide.md)",
                "![Demo](images/demo.png)",
                "```",
                "",
                "~~~md",
                "[Guide](Guide.md)",
                "~~~",
                "",
            ]
        ),
        encoding="utf-8",
    )
    (source_dir / "Guide.md").write_text("# Guide\n\nBack to [Home](Home.md).\n", encoding="utf-8")
    (source_dir / "_Sidebar.md").write_text(
        "- [Home](Home.md)\n- [Guide](Guide.md)\n", encoding="utf-8"
    )


def test_sync_rewrites_local_links_and_images_while_preserving_code_blocks(tmp_path):
    source = tmp_path / "source"
    target = tmp_path / "wiki-checkout"
    _seed_source_wiki(source)
    (target / ".git").mkdir(parents=True)
    (target / ".git" / "HEAD").write_text("ref: refs/heads/master\n", encoding="utf-8")
    (target / "Obsolete-Page.md").write_text("old\n", encoding="utf-8")
    (target / "stale-dir").mkdir()
    (target / "stale-dir" / "leftover.txt").write_text("old\n", encoding="utf-8")

    result = sync_wiki_directory(
        source_dir=source,
        target_dir=target,
        repo="example-org/sample-repo",
        ref="main",
        source_prefix="docs/wiki",
    )

    assert set(result.written) == {"Home.md", "Guide.md", "_Sidebar.md"}
    assert result.unchanged == ()
    assert set(result.removed) == {"Obsolete-Page.md", "stale-dir"}

    assert (target / ".git" / "HEAD").is_file()
    assert not (target / "Obsolete-Page.md").exists()
    assert not (target / "stale-dir").exists()
    assert not (target / "images").exists()

    rendered_home = (target / "Home.md").read_text(encoding="utf-8")
    assert (
        "![Demo screenshot](https://raw.githubusercontent.com/example-org/sample-repo/main/docs/wiki/images/demo.png)"
        in rendered_home
    )
    assert (
        '![Relative shot](https://raw.githubusercontent.com/example-org/sample-repo/main/docs/wiki/images/demo.png "Demo Title")'
        in rendered_home
    )
    assert (
        "Read [Guide](https://github.com/example-org/sample-repo/wiki/Guide) "
        "or [Section](https://github.com/example-org/sample-repo/wiki/Guide#install-steps)."
        in rendered_home
    )
    assert (
        "Inline code label [`Guide.md`](https://github.com/example-org/sample-repo/wiki/Guide) "
        "still rewrites its target." in rendered_home
    )
    assert (
        "External [Repo](https://example.invalid/repo/blob/main/README.md) stays unchanged."
        in rendered_home
    )
    assert (
        "Anchor [Local](#overview) and missing [Ghost](Missing.md) stay unchanged." in rendered_home
    )
    assert (
        "Inline code `[Guide](Guide.md)` and `![Demo](images/demo.png)` stay unchanged."
        in rendered_home
    )
    assert "```markdown\n[Guide](Guide.md)\n![Demo](images/demo.png)\n```" in rendered_home
    assert "~~~md\n[Guide](Guide.md)\n~~~" in rendered_home

    # Second run with identical source is completely idempotent.
    second = sync_wiki_directory(
        source_dir=source,
        target_dir=target,
        repo="example-org/sample-repo",
        ref="main",
        source_prefix="docs/wiki",
    )
    assert second.written == ()
    assert set(second.unchanged) == {"Home.md", "Guide.md", "_Sidebar.md"}
    assert second.removed == ()


def test_rewrite_blocks_parent_directory_traversal_targets(tmp_path):
    source = tmp_path / "docs" / "wiki"
    source.mkdir(parents=True)
    (source / "Home.md").write_text("# Home\n", encoding="utf-8")
    (tmp_path / "docs" / "secret.md").write_text("secret\n", encoding="utf-8")
    (tmp_path / "docs" / "outside.png").write_bytes(b"png")

    text = "[Escape](../secret.md) and ![Outside](../outside.png)"
    rewritten = rewrite_markdown_for_wiki(
        text,
        source_dir=source,
        available_pages={"Home.md"},
        repo="example-org/sample-repo",
        ref="main",
    )

    assert rewritten == text


def test_sync_unlinks_target_symlinks_instead_of_writing_through_them(tmp_path):
    source = tmp_path / "source"
    target = tmp_path / "target"
    outside = tmp_path / "outside.md"
    outside.write_text("untouched external content\n", encoding="utf-8")
    _seed_source_wiki(source)
    target.mkdir()
    (target / "Home.md").symlink_to(outside)

    sync_wiki_directory(
        source_dir=source,
        target_dir=target,
        repo="example-org/sample-repo",
        ref="main",
    )

    assert outside.read_text(encoding="utf-8") == "untouched external content\n"
    assert not (target / "Home.md").is_symlink()
    assert (target / "Home.md").is_file()


@pytest.mark.parametrize(
    "kwargs,expected_error",
    [
        ({"repo": "not-a-slug", "ref": "main"}, "Invalid repository slug"),
        ({"repo": "owner/repo", "ref": "   "}, "must not be empty"),
    ],
)
def test_sync_rejects_invalid_arguments(tmp_path, kwargs, expected_error):
    source = tmp_path / "source"
    target = tmp_path / "target"
    _seed_source_wiki(source)
    target.mkdir()

    with pytest.raises(ValueError, match=expected_error):
        sync_wiki_directory(source_dir=source, target_dir=target, **kwargs)


def test_sync_rejects_missing_or_identical_directories(tmp_path):
    source = tmp_path / "source"
    _seed_source_wiki(source)

    with pytest.raises(FileNotFoundError):
        sync_wiki_directory(
            source_dir=tmp_path / "missing",
            target_dir=source,
            repo="owner/repo",
            ref="main",
        )

    with pytest.raises(ValueError, match="must be distinct"):
        sync_wiki_directory(
            source_dir=source,
            target_dir=source,
            repo="owner/repo",
            ref="main",
        )


def test_cli_returns_nonzero_on_invalid_input(tmp_path, capsys):
    exit_code = main(
        [
            "--source",
            str(tmp_path / "does-not-exist"),
            "--target",
            str(tmp_path),
            "--repo",
            "owner/repo",
        ]
    )
    assert exit_code == 1
    assert "Wiki sync failed:" in capsys.readouterr().err


def test_repository_docs_wiki_renders_with_no_unrewritten_relative_wiki_links(tmp_path):
    target = tmp_path / "rendered-wiki"
    target.mkdir()

    result = sync_wiki_directory(
        source_dir=ROOT / "docs/wiki",
        target_dir=target,
        repo="example-org/sample-repo",
        ref="main",
        source_prefix="docs/wiki",
    )

    rendered_names = set(result.written)
    assert {"Home.md", "_Sidebar.md", "_Footer.md"} <= rendered_names

    local_link_re = re.compile(
        r"!?\[[^\]]*\]\(((?:\./)?(?:images/[^)]+|[^):/#]+\.md(?:#[^)]*)?))\)"
    )
    for md_file in sorted(target.glob("*.md")):
        in_fence = False
        fence_char = ""
        fence_len = 0
        for line in md_file.read_text(encoding="utf-8").splitlines():
            if in_fence:
                if re.match(rf"^[ ]{{0,3}}{re.escape(fence_char)}{{{fence_len},}}[ \t]*$", line):
                    in_fence = False
                continue
            fence_match = re.match(r"^[ ]{0,3}(`{3,}|~{3,})", line)
            if fence_match:
                in_fence = True
                fence_char = fence_match.group(1)[0]
                fence_len = len(fence_match.group(1))
                continue
            stripped_code = re.sub(r"`[^`]+`", "", line)
            matches = local_link_re.findall(stripped_code)
            assert not matches, f"{md_file.name} retained unrewritten relative targets: {matches}"


def test_wiki_sync_workflow_follows_repository_security_contracts():
    workflow = yaml.safe_load(
        (ROOT / ".github/workflows/wiki-sync.yml").read_text(encoding="utf-8")
    )
    events = workflow.get("on", workflow.get(True))

    assert "push" in events
    assert "workflow_dispatch" in events
    assert "pull_request" not in events
    assert "docs/wiki/**" in events["push"]["paths"]
    assert "scripts/sync_wiki.py" in events["push"]["paths"]

    assert workflow["permissions"] == {"contents": "read"}
    assert workflow["concurrency"]["cancel-in-progress"] is False

    job = workflow["jobs"]["sync"]
    assert job["permissions"] == {"contents": "write"}

    checkouts = [
        step for step in job["steps"] if step.get("uses", "").startswith("actions/checkout@")
    ]
    assert len(checkouts) == 2
    for step in checkouts:
        sha = step["uses"].split("@", 1)[1]
        assert re.fullmatch(r"[0-9a-f]{40}", sha), f"Checkout action must be SHA-pinned: {step}"

    main_checkout, wiki_checkout = checkouts
    assert main_checkout["with"]["ref"] == "${{ github.sha }}"
    assert main_checkout["with"]["persist-credentials"] is False
    assert wiki_checkout["with"]["repository"] == "${{ github.repository }}.wiki"
    assert wiki_checkout["with"]["persist-credentials"] is True


def test_sync_wiki_keeps_github_publication_english_only(tmp_path: Path):
    source = tmp_path / "source"
    target = tmp_path / "target"
    source.mkdir()
    target.mkdir()
    (source / "Home.md").write_text("# Home\n", encoding="utf-8")
    localized = source / "locales" / "de-DE"
    localized.mkdir(parents=True)
    (localized / "Home.md").write_text("# Startseite\n", encoding="utf-8")
    (localized / "manifest.json").write_text("{}", encoding="utf-8")
    (localized / "navigation.json").write_text("{}", encoding="utf-8")

    result = sync_wiki_directory(
        source_dir=source,
        target_dir=target,
        repo="example-org/sample-repo",
        ref="main",
    )
    assert result.written == ("Home.md",)
    assert not (target / "locales").exists()
