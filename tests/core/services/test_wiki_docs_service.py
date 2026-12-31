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


def test_localized_sidebar_preserves_order_and_bilingual_titles(tmp_path: Path):
    import json

    wiki = tmp_path / "wiki"
    wiki.mkdir()
    (wiki / "Home.md").write_text("# Home\n", encoding="utf-8")
    (wiki / "Quickstart.md").write_text("# Quickstart\n", encoding="utf-8")
    (wiki / "_Sidebar.md").write_text(
        "### Start Here\n- [Home](Home.md)\n- [Quickstart](Quickstart.md)\n",
        encoding="utf-8",
    )
    de_dir = wiki / "locales" / "de-DE"
    de_dir.mkdir(parents=True)
    (de_dir / "navigation.json").write_text(
        json.dumps(
            {
                "categories": {"start_here": "Hier starten"},
                "pages": {"Quickstart": "Schnellstart"},
            }
        ),
        encoding="utf-8",
    )

    cats = WikiDocsService.parse_sidebar(wiki, locale="de-DE")
    assert len(cats) == 1
    assert cats[0].title == "Hier starten"
    assert cats[0].english_title == "Start Here"
    assert cats[0].category_id == "start_here"
    assert [(t.page_id, t.title, t.english_title) for t in cats[0].topics] == [
        ("Home", "Home", "Home"),
        ("Quickstart", "Schnellstart", "Quickstart"),
    ]

    # Corrupt navigation.json falls back cleanly to English labels
    (de_dir / "navigation.json").write_text("{", encoding="utf-8")
    cats_fallback = WikiDocsService.parse_sidebar(wiki, locale="de-DE")
    assert cats_fallback[0].title == "Start Here"
    assert [t.title for t in cats_fallback[0].topics] == ["Home", "Quickstart"]


def test_resolve_page_freshness_fallback_and_containment(tmp_path: Path, monkeypatch):
    import json

    wiki = tmp_path / "wiki"
    wiki.mkdir()
    home = wiki / "Home.md"
    home.write_text("# Home\n\nEnglish home.", encoding="utf-8")
    outdated = wiki / "Outdated.md"
    outdated.write_text("# Outdated\n\nUpdated English.", encoding="utf-8")
    withdrawn = wiki / "Withdrawn.md"
    withdrawn.write_text("# Withdrawn\n\nSafe English.", encoding="utf-8")
    broken = wiki / "Broken.md"
    broken.write_text("# Broken\n\nEnglish fallback.", encoding="utf-8")
    empty_page = wiki / "Empty.md"
    empty_page.write_text("# Empty\n\nEnglish fallback.", encoding="utf-8")
    escaped = wiki / "Escaped.md"
    escaped.write_text("# Escaped\n\nEnglish fallback.", encoding="utf-8")
    missing = wiki / "Missing.md"
    missing.write_text("# Missing\n\nEnglish only.", encoding="utf-8")

    de_dir = wiki / "locales" / "de-DE"
    de_dir.mkdir(parents=True)
    (de_dir / "Home.md").write_text("# Startseite\n\n[Missing](Missing.md)", encoding="utf-8")
    (de_dir / "Outdated.md").write_text("# Veraltet\n\nAlte Anleitung.", encoding="utf-8")
    (de_dir / "Withdrawn.md").write_text("# Zurückgezogen\n\nUnsicher.", encoding="utf-8")
    (de_dir / "Broken.md").write_bytes(b"\xff\xfe\xfd")
    (de_dir / "Empty.md").write_text("   \n", encoding="utf-8")
    outside = tmp_path / "outside.md"
    outside.write_text("# Secret", encoding="utf-8")
    (de_dir / "Escaped.md").symlink_to(outside)

    (de_dir / "manifest.json").write_text(
        json.dumps(
            {
                "version": 1,
                "locale": "de-DE",
                "pages": {
                    "Home": {"english_sha256": WikiDocsService.english_digest(home)},
                    "Outdated": {"english_sha256": "0" * 64},
                    "Withdrawn": {
                        "english_sha256": "0" * 64,
                        "withdrawn": True,
                    },
                },
            }
        ),
        encoding="utf-8",
    )

    res_home = WikiDocsService.resolve_page(wiki, "Home.md", locale="de-DE")
    assert res_home is not None
    assert (res_home.status, res_home.resolved_locale, res_home.page_id) == (
        "current",
        "de-DE",
        "Home",
    )
    assert "Startseite" in res_home.content

    # Relative link inside translated page resolves to canonical English root
    linked = WikiDocsService.resolve_doc_path(
        wiki, "Missing.md", current_file=res_home.resolved_path
    )
    assert linked == missing.resolve()

    res_outdated = WikiDocsService.resolve_page(wiki, "Outdated.md", locale="de-DE")
    assert res_outdated is not None
    assert (res_outdated.status, res_outdated.resolved_locale) == ("outdated", "de-DE")
    res_forced_en = WikiDocsService.resolve_page(
        wiki, "Outdated.md", locale="de-DE", force_english=True
    )
    assert res_forced_en is not None
    assert (res_forced_en.status, res_forced_en.resolved_locale) == ("english", "en-US")
    assert "Updated English." in res_forced_en.content

    res_withdrawn = WikiDocsService.resolve_page(wiki, "Withdrawn.md", locale="de-DE")
    assert res_withdrawn is not None
    assert (res_withdrawn.status, res_withdrawn.fallback_reason, res_withdrawn.resolved_locale) == (
        "fallback",
        "withdrawn",
        "en-US",
    )
    assert "Safe English." in res_withdrawn.content

    for page_name, expected_reason in (
        ("Broken.md", "unreadable"),
        ("Empty.md", "invalid"),
        ("Escaped.md", "missing"),
        ("Missing.md", "missing"),
    ):
        res = WikiDocsService.resolve_page(wiki, page_name, locale="de-DE")
        assert res is not None
        assert res.status == "fallback"
        assert res.fallback_reason == expected_reason
        assert res.resolved_locale == "en-US"


def test_validate_localized_wiki_checks_assets_anchors_and_containment(tmp_path: Path):
    import json

    wiki = tmp_path / "wiki"
    (wiki / "images").mkdir(parents=True)
    (wiki / "images" / "shot.png").write_bytes(b"PNG")
    home = wiki / "Home.md"
    home.write_text('# Home\n\n<a id="setup"></a>\n## Setup\n', encoding="utf-8")
    guide = wiki / "Guide.md"
    guide.write_text("# Guide\n\n[Setup](Home.md#setup)\n", encoding="utf-8")

    de_dir = wiki / "locales" / "de-DE"
    de_dir.mkdir(parents=True)
    (de_dir / "Home.md").write_text(
        '# Startseite\n\n<a id="setup"></a>\n## Einrichtung\n\n'
        "![Shot](images/shot.png)\n[Anleitung](Guide.md)\n[Abschnitt](#setup)\n",
        encoding="utf-8",
    )
    (de_dir / "manifest.json").write_text(
        json.dumps(
            {
                "version": 1,
                "locale": "de-DE",
                "pages": {"Home": {"english_sha256": WikiDocsService.english_digest(home)}},
            }
        ),
        encoding="utf-8",
    )

    reports = WikiDocsService.validate_localized_wiki(wiki)
    assert len(reports) == 1
    assert reports[0].errors == ()
    assert reports[0].current == ("Home",)
    assert reports[0].missing == ("Guide",)

    # Introduce broken link, missing asset, broken anchor, and orphan page
    (de_dir / "Home.md").write_text(
        "# Startseite\n\n![Missing](images/missing.png)\n[Bad](NoSuch.md)\n[Frag](#missing-id)\n",
        encoding="utf-8",
    )
    (de_dir / "Orphan.md").write_text("# Orphan\n", encoding="utf-8")
    bad_reports = WikiDocsService.validate_localized_wiki(wiki)
    joined = "\n".join(bad_reports[0].errors)
    assert "missing or invalid asset" in joined
    assert "broken link" in joined
    assert "missing anchor '#setup'" in joined
    assert "broken anchor" in joined
    assert "no matching English page" in joined


def test_generated_glossary_resolves_current_and_is_excluded_from_manual_help_queues(
    tmp_path: Path,
):
    import json

    wiki = tmp_path / "wiki"
    wiki.mkdir()
    home = wiki / "Home.md"
    home.write_text("# Home\n", encoding="utf-8")
    guide = wiki / "Guide.md"
    guide.write_text("# Guide\n", encoding="utf-8")
    glossary = wiki / "Glossary.md"
    glossary.write_text("# Glossary\n\n## Staging\n\n[Staging guide](Guide.md)\n", encoding="utf-8")

    de_dir = wiki / "locales" / "de-DE"
    de_dir.mkdir(parents=True)
    (de_dir / "Home.md").write_text("# Startseite\n", encoding="utf-8")
    (de_dir / "Glossary.md").write_text(
        "# Glossar\n\n## Bereitstellung\n\n[Bereitstellung-Leitfaden](Guide.md)\n",
        encoding="utf-8",
    )
    (de_dir / "navigation.json").write_text(
        json.dumps({"pages": {"Glossary": "Glossar"}}), encoding="utf-8"
    )
    (de_dir / "manifest.json").write_text(
        json.dumps(
            {
                "version": 1,
                "locale": "de-DE",
                "pages": {"Home": {"english_sha256": WikiDocsService.english_digest(home)}},
            }
        ),
        encoding="utf-8",
    )

    # Generated localized Glossary resolves as current without needing a manifest.json entry.
    resolved_glossary = WikiDocsService.resolve_page(wiki, "Glossary.md", locale="de-DE")
    assert resolved_glossary is not None
    assert resolved_glossary.status == "current"
    assert resolved_glossary.resolved_locale == "de-DE"
    assert "# Glossar" in resolved_glossary.content

    # Validation tracks Glossary under generated, NOT current/outdated/missing (no double-counting).
    reports = WikiDocsService.validate_localized_wiki(wiki)
    assert len(reports) == 1
    rep = reports[0]
    assert rep.errors == ()
    assert rep.current == ("Home",)
    assert rep.outdated == ()
    assert rep.missing == ("Guide",)
    assert rep.generated == ("Glossary",)

    # Even when a locale has no localized Glossary.md, Glossary is not queued in missing.
    (de_dir / "Glossary.md").unlink()
    rep_no_glossary = WikiDocsService.validate_localized_wiki(wiki)[0]
    assert rep_no_glossary.missing == ("Guide",)
    assert rep_no_glossary.generated == ()

    # Tracking generated Glossary in manual manifest.json is rejected.
    (de_dir / "manifest.json").write_text(
        json.dumps(
            {
                "version": 1,
                "locale": "de-DE",
                "pages": {
                    "Home": {"english_sha256": WikiDocsService.english_digest(home)},
                    "Glossary": {"english_sha256": WikiDocsService.english_digest(glossary)},
                },
            }
        ),
        encoding="utf-8",
    )
    rep_bad = WikiDocsService.validate_localized_wiki(wiki)[0]
    assert any("generated page 'Glossary'" in err for err in rep_bad.errors)


def test_resolve_doc_path_rejects_extensionless_symlink_escaping_wiki(tmp_path: Path):
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    outside = tmp_path / "private.md"
    outside.write_text("# Secret", encoding="utf-8")
    (wiki / "Escape.md").symlink_to(outside)

    assert WikiDocsService.resolve_doc_path(wiki, "Escape") is None
    assert WikiDocsService.resolve_doc_path(wiki, "Escape#section") is None


def test_symlinked_locales_dir_outside_wiki_is_rejected(tmp_path: Path):
    import json

    wiki = tmp_path / "wiki"
    wiki.mkdir()
    home = wiki / "Home.md"
    home.write_text("# Home\n\nEnglish home.", encoding="utf-8")
    (wiki / "_Sidebar.md").write_text("### Start Here\n- [Home](Home.md)\n", encoding="utf-8")

    external_locales = tmp_path / "external_locales"
    de_dir = external_locales / "de-DE"
    de_dir.mkdir(parents=True)
    (de_dir / "Home.md").write_text("# External\n", encoding="utf-8")
    (de_dir / "navigation.json").write_text(
        json.dumps({"categories": {"start_here": "Externe Kategorie"}}),
        encoding="utf-8",
    )
    (de_dir / "manifest.json").write_text(
        json.dumps(
            {
                "version": 1,
                "locale": "de-DE",
                "pages": {"Home": {"english_sha256": WikiDocsService.english_digest(home)}},
            }
        ),
        encoding="utf-8",
    )
    (wiki / "locales").symlink_to(external_locales, target_is_directory=True)

    cats = WikiDocsService.parse_sidebar(wiki, locale="de-DE")
    assert cats[0].title == "Start Here"

    resolved = WikiDocsService.resolve_page(wiki, "Home.md", locale="de-DE")
    assert resolved is not None
    assert resolved.status == "fallback"
    assert resolved.fallback_reason == "missing"
    assert resolved.resolved_locale == "en-US"
    assert "English home." in resolved.content

    reports = WikiDocsService.validate_localized_wiki(wiki)
    assert len(reports) == 1
    assert any("escapes wiki directory" in err for err in reports[0].errors)


def test_resolve_page_containment_and_locales_string_remapping(tmp_path: Path, monkeypatch):
    import json

    repo = tmp_path / "repo"
    monkeypatch.setattr(
        wiki_docs_service,
        "__file__",
        str(repo / "src/dunamodmanager/core/services/wiki_docs_service.py"),
    )
    wiki = repo / "wiki"
    wiki.mkdir(parents=True)
    home = wiki / "Home.md"
    home.write_text("# Home\n\nEnglish home.", encoding="utf-8")
    de_dir = wiki / "locales" / "de-DE"
    de_dir.mkdir(parents=True)
    de_home = de_dir / "Home.md"
    de_home.write_text("# Startseite\n\nDeutsche Startseite.", encoding="utf-8")
    (de_dir / "manifest.json").write_text(
        json.dumps(
            {
                "version": 1,
                "locale": "de-DE",
                "pages": {"Home": {"english_sha256": WikiDocsService.english_digest(home)}},
            }
        ),
        encoding="utf-8",
    )

    # Arbitrary path outside wiki_root and dev_root is rejected.
    external = tmp_path / "outside.md"
    external.write_text("# Outside", encoding="utf-8")
    assert WikiDocsService.resolve_page(wiki, external) is None

    # Non-hidden Markdown doc under dev_root remains accessible.
    repo_doc = repo / "Guide.md"
    repo_doc.write_text("# Repo Guide\n", encoding="utf-8")
    repo_res = WikiDocsService.resolve_page(wiki, repo_doc)
    assert repo_res is not None
    assert repo_res.canonical_path == repo_doc.resolve()

    # String target inside locales/ remaps back to canonical English source.
    remapped_en = WikiDocsService.resolve_page(wiki, "locales/de-DE/Home.md", locale="en-US")
    assert remapped_en is not None
    assert remapped_en.status == "english"
    assert remapped_en.canonical_path == home.resolve()
    assert remapped_en.resolved_path == home.resolve()
    assert "English home." in remapped_en.content

    remapped_de = WikiDocsService.resolve_page(wiki, "locales/de-DE/Home.md", locale="de-DE")
    assert remapped_de is not None
    assert remapped_de.status == "current"
    assert remapped_de.canonical_path == home.resolve()
    assert remapped_de.resolved_path == de_home.resolve()
    assert "Deutsche Startseite." in remapped_de.content


def test_load_manifest_rejects_mismatched_locale(tmp_path: Path):
    import json

    wiki = tmp_path / "wiki"
    wiki.mkdir()
    home = wiki / "Home.md"
    home.write_text("# Home\n\nEnglish home.", encoding="utf-8")
    de_dir = wiki / "locales" / "de-DE"
    de_dir.mkdir(parents=True)
    (de_dir / "Home.md").write_text("# Startseite\n", encoding="utf-8")
    (de_dir / "manifest.json").write_text(
        json.dumps(
            {
                "version": 1,
                "locale": "fr-FR",
                "pages": {"Home": {"english_sha256": WikiDocsService.english_digest(home)}},
            }
        ),
        encoding="utf-8",
    )

    assert WikiDocsService._load_manifest(de_dir) == {}
    resolved = WikiDocsService.resolve_page(wiki, "Home.md", locale="de-DE")
    assert resolved is not None
    assert resolved.status == "outdated"


def test_validate_localized_wiki_checks_navigation_schema_and_orphan_manifest(tmp_path: Path):
    import json

    wiki = tmp_path / "wiki"
    wiki.mkdir()
    home = wiki / "Home.md"
    home.write_text("# Home\n", encoding="utf-8")
    guide = wiki / "Guide.md"
    guide.write_text("# Guide\n", encoding="utf-8")
    (wiki / "_Sidebar.md").write_text(
        "### Start Here\n- [Home](Home.md)\n- [Guide](Guide.md)\n",
        encoding="utf-8",
    )
    de_dir = wiki / "locales" / "de-DE"
    de_dir.mkdir(parents=True)
    (de_dir / "Home.md").write_text("# Startseite\n", encoding="utf-8")
    (de_dir / "navigation.json").write_text(
        json.dumps(
            {
                "version": 1,
                "unexpected_key": True,
                "categories": {"start_here": "Hier starten", "no_such_cat": "Unbekannt"},
                "pages": {"Home": "Startseite"},
            }
        ),
        encoding="utf-8",
    )
    (de_dir / "manifest.json").write_text(
        json.dumps(
            {
                "version": 1,
                "locale": "de-DE",
                "pages": {
                    "Home": {"english_sha256": WikiDocsService.english_digest(home)},
                    "Guide": {"english_sha256": WikiDocsService.english_digest(guide)},
                },
            }
        ),
        encoding="utf-8",
    )

    report = WikiDocsService.validate_localized_wiki(wiki)[0]
    joined = "\n".join(report.errors)
    assert "unknown top-level key 'unexpected_key'" in joined
    assert "unknown category ID 'no_such_cat'" in joined
    assert "orphan entry 'Guide'" in joined


def test_parse_sidebar_fallback_uses_localized_documentation_category_label(tmp_path: Path):
    import json

    wiki = tmp_path / "wiki"
    wiki.mkdir()
    (wiki / "Alpha-Guide.md").write_text("# Alpha\n", encoding="utf-8")
    de_dir = wiki / "locales" / "de-DE"
    de_dir.mkdir(parents=True)
    (de_dir / "navigation.json").write_text(
        json.dumps(
            {
                "categories": {"documentation": "Dokumentation"},
                "pages": {"Alpha-Guide": "Alpha-Leitfaden"},
            }
        ),
        encoding="utf-8",
    )

    cats = WikiDocsService.parse_sidebar(wiki, locale="de-DE")
    assert len(cats) == 1
    assert cats[0].title == "Dokumentation"
    assert cats[0].english_title == "Documentation"
    assert cats[0].topics[0].title == "Alpha-Leitfaden"


def test_repository_wiki_locales_pass_validation():
    repo_root = Path(__file__).resolve().parents[3]
    wiki_root = repo_root / "docs" / "wiki"
    locales_root = wiki_root / "locales"
    expected_locales = (
        sorted(
            entry.name
            for entry in locales_root.iterdir()
            if not entry.name.startswith(".") and (entry.is_dir() or entry.is_symlink())
        )
        if locales_root.is_dir()
        else []
    )
    reports = WikiDocsService.validate_localized_wiki(wiki_root)
    assert [report.locale for report in reports] == expected_locales
    for report in reports:
        assert report.errors == (), f"{report.locale} validation errors: {report.errors}"
