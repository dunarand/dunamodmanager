"""Unit tests for WikiDocsService."""

import errno
from pathlib import Path

import pytest

from dunamodmanager.core.services import wiki_docs_service
from dunamodmanager.core.services.wiki_docs_service import (
    WikiDocsService,
)


def test_resolve_wiki_dir_finds_repo_docs():
    """Verify resolve_wiki_dir locates the bundled docs/wiki directory."""
    wiki_dir = WikiDocsService.resolve_wiki_dir()
    assert wiki_dir is not None
    assert wiki_dir.is_dir()
    assert (wiki_dir / "Home.md").is_file()


def test_resolve_wiki_dir_with_custom_override(tmp_path: Path):
    """Verify resolve_wiki_dir respects a custom valid directory containing Home.md."""
    custom = tmp_path / "custom_wiki"
    custom.mkdir()
    (custom / "Home.md").write_text("# Welcome", encoding="utf-8")

    resolved = WikiDocsService.resolve_wiki_dir(custom)
    assert resolved == custom.resolve()


def test_parse_sidebar_real_wiki():
    """Verify parsing the real docs/wiki/_Sidebar.md yields structured categories and topics."""
    wiki_dir = WikiDocsService.resolve_wiki_dir()
    assert wiki_dir is not None

    categories = WikiDocsService.parse_sidebar(wiki_dir)
    assert len(categories) >= 3

    start_pages = [topic.filename for topic in categories[0].topics]
    assert start_pages[:3] == ["Home.md", "Installation-Guide.md", "Quickstart-Tutorial.md"]

    guide_groups = [{topic.filename for topic in category.topics} for category in categories[1:]]
    assert any({"Deployment-Health.md", "Deploy-Order.md"} <= group for group in guide_groups)


def test_parse_sidebar_fallback_when_no_sidebar(tmp_path: Path):
    """Verify fallback alphabetical scan when _Sidebar.md is absent."""
    doc_dir = tmp_path / "wiki"
    doc_dir.mkdir()
    (doc_dir / "Alpha-Guide.md").write_text("# Alpha", encoding="utf-8")
    (doc_dir / "Beta-Guide.md").write_text("# Beta", encoding="utf-8")
    (doc_dir / "_Footer.md").write_text("Footer", encoding="utf-8")

    categories = WikiDocsService.parse_sidebar(doc_dir)
    assert len(categories) == 1
    assert categories[0].title == "Documentation"
    filenames = [t.filename for t in categories[0].topics]
    assert filenames == ["Alpha-Guide.md", "Beta-Guide.md"]
    assert "_Footer.md" not in filenames


def test_resolve_doc_path_security_and_anchors(tmp_path: Path):
    """Verify path traversal prevention and anchor fragment stripping."""
    wiki_dir = tmp_path / "wiki"
    wiki_dir.mkdir()
    doc_a = wiki_dir / "DocA.md"
    doc_a.write_text("# Doc A", encoding="utf-8")

    # Outside wiki directory
    secret = tmp_path / "secret.txt"
    secret.write_text("classified", encoding="utf-8")

    # 1. Valid resolution
    res = WikiDocsService.resolve_doc_path(wiki_dir, "DocA.md")
    assert res == doc_a.resolve()

    # 2. Resolution with anchor
    res_anchor = WikiDocsService.resolve_doc_path(wiki_dir, "DocA.md#some-section")
    assert res_anchor == doc_a.resolve()

    # 3. Path traversal attack
    res_traversal = WikiDocsService.resolve_doc_path(wiki_dir, "../secret.txt")
    assert res_traversal is None

    # 4. Non-existent file
    res_nonexistent = WikiDocsService.resolve_doc_path(wiki_dir, "Missing.md")
    assert res_nonexistent is None


def test_read_doc_content(tmp_path: Path):
    """Verify reading doc content handles valid and missing files."""
    doc = tmp_path / "test.md"
    doc.write_text("# Test Title\n\nContent here.", encoding="utf-8")

    content = WikiDocsService.read_doc_content(doc)
    assert "# Test Title" in content

    missing = tmp_path / "missing.md"
    missing_content = WikiDocsService.read_doc_content(missing)
    assert "Document Not Found" in missing_content


def test_doc_resolution_rejects_symlink_outside_wiki(tmp_path):
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    outside = tmp_path / "private.md"
    outside.write_text("# Outside")
    (wiki / "Link.md").symlink_to(outside)

    assert WikiDocsService.resolve_doc_path(wiki, "Link.md") is None


def test_doc_resolution_rejects_hidden_repository_directory(tmp_path, monkeypatch):
    monkeypatch.setattr(
        wiki_docs_service,
        "__file__",
        str(tmp_path / "src/dunamodmanager/core/services/wiki_docs_service.py"),
    )
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    hidden = tmp_path / ".drafts"
    hidden.mkdir()
    (hidden / "Notes.md").write_text("# Private notes")
    public = tmp_path / "Guide.md"
    public.write_text("# Guide")

    assert WikiDocsService.resolve_doc_path(wiki, "../Guide.md") == public
    assert WikiDocsService.resolve_doc_path(wiki, "../.drafts/Notes.md") is None


def test_resolve_extensionless_doc_path_with_anchor(tmp_path):
    doc = tmp_path / "Guide.md"
    doc.write_text("# Guide")

    assert WikiDocsService.resolve_doc_path(tmp_path, "Guide#intro") == doc


@pytest.mark.parametrize("sidebar_problem", ["malformed", "unreadable"])
def test_sidebar_failure_falls_back_to_visible_pages(tmp_path, monkeypatch, sidebar_problem):
    wiki = tmp_path / "wiki"
    hidden = wiki / ".drafts"
    hidden.mkdir(parents=True)
    (hidden / "Notes.md").write_text("# Private notes")
    (wiki / ".Draft.md").write_text("# Unpublished")
    (wiki / "Guide.md").write_text("# Guide")
    (wiki / "About.md").write_text("# About")
    sidebar = wiki / "_Sidebar.md"
    sidebar.write_text("### Invalid navigation\n- [Broken link](Missing.md)")
    original_read_text = Path.read_text

    def denied(path, *args, **kwargs):
        if path == sidebar:
            raise PermissionError(errno.EACCES, "sidebar unreadable", path)
        return original_read_text(path, *args, **kwargs)

    if sidebar_problem == "unreadable":
        monkeypatch.setattr(Path, "read_text", denied)

    categories = WikiDocsService.parse_sidebar(wiki)
    assert len(categories) == 1
    assert [topic.path for topic in categories[0].topics] == [wiki / "About.md", wiki / "Guide.md"]
