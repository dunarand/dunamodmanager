"""Contracts for glossary generation and terminology review."""

import stat
from pathlib import Path

import pytest
import yaml

from scripts.i18n_tools.terminology import (
    RegistryLoader,
    concept_source_digest,
    load_locale_companion,
    load_registry,
    main,
    resolve_locale_terms,
    sync_glossaries,
)


@pytest.fixture
def project(tmp_path: Path) -> Path:
    wiki = tmp_path / "docs/wiki"
    wiki.mkdir(parents=True)
    (wiki / "Guide.md").write_text("# Guide\n", encoding="utf-8")
    entry = {
        "term": "Example view",
        "definition": "The place to see examples.",
        "example": "Open the example view.",
        "implementation": ["ExampleView"],
        "guidance": "Use the screen name.",
        "related": [],
        "avoid": ["Old screen"],
        "guide": "Guide.md",
    }
    (wiki.parent / "terminology.yaml").write_text(
        yaml.safe_dump({"example": entry}), encoding="utf-8"
    )
    return tmp_path


def test_check_is_read_only_and_generation_is_repeatable(project: Path) -> None:
    page = project / "docs/wiki/Glossary.md"
    assert main([], root=project) == 1
    assert not page.exists()
    assert main(["--write"], root=project) == 0
    original = page.read_bytes()
    assert b"(Guide.md)" in original
    assert b"ExampleView" not in original
    assert main([], root=project) == 0
    assert main(["--write"], root=project) == 0
    assert page.read_bytes() == original
    page.write_text("stale", encoding="utf-8")
    assert main([], root=project) == 1
    assert page.read_text(encoding="utf-8") == "stale"


@pytest.mark.parametrize(
    "change",
    [
        {"term": ""},
        {"example": None},
        {"related": ["absent"]},
        {"related": ["example"]},
        {"implementation": []},
        {"guide": "../Guide.md"},
        {"guide": "Missing.md"},
        {"unknown": "field"},
        {"avoid": "Old screen"},
        {"avoid": ["EXAMPLE VIEW"]},
    ],
)
def test_invalid_registry_preserves_published_page(project: Path, change: dict) -> None:
    path = project / "docs/terminology.yaml"
    assert main(["--write"], root=project) == 0
    page = project / "docs/wiki/Glossary.md"
    original = page.read_bytes()
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data["example"].update(change)
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    assert main(["--write"], root=project) == 1
    assert page.read_bytes() == original


def test_duplicate_concept_rejected(project: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = project / "docs/terminology.yaml"
    path.write_text(path.read_text(encoding="utf-8") * 2, encoding="utf-8")
    assert main(["--write"], root=project) == 1
    assert "Duplicate key" in capsys.readouterr().err


def test_audit_reports_context_without_rewriting_sources(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    paths = [
        "docs/wiki/Guide.md",
        "src/dunamodmanager/cli/command.py",
        "src/dunamodmanager/translations/en-US.json",
        "src/dunamodmanager/configs/plugins/test_game/translations/en-US.json",
        "src/dunamodmanager/configs/plugins/test_game/tools.yaml",
    ]
    content = 'Old screens\n"old\n  SCREEN"\n'
    for name in paths:
        path = project / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    assert main(["--write", "--audit"], root=project) == 0
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == len(paths)
    for name in paths:
        assert any(f"{name}:2:" in line and "Example view" in line for line in lines)
        assert (project / name).read_text(encoding="utf-8") == content


def test_partial_locale_companion_fallback_and_repeatable_generation(project: Path) -> None:
    docs = project / "docs"
    wiki = docs / "wiki"
    (wiki / "Second.md").write_text("# Second\n", encoding="utf-8")
    registry_data = yaml.safe_load((docs / "terminology.yaml").read_text(encoding="utf-8"))
    registry_data["second_concept"] = {
        "term": "Second action",
        "definition": "Performs the second action.",
        "example": "Run the second action.",
        "implementation": ["SecondAction"],
        "guidance": "Use verb form.",
        "related": ["example"],
        "avoid": [],
        "guide": "Second.md",
    }
    (docs / "terminology.yaml").write_text(yaml.safe_dump(registry_data), encoding="utf-8")
    registry = load_registry(docs)

    comp_dir = docs / "terminology"
    comp_dir.mkdir()
    (comp_dir / "de-DE.yaml").write_text(
        yaml.safe_dump(
            {
                "_glossary": {
                    "title": "Glossar",
                    "intro": "Unterscheidung wichtiger Begriffe.",
                    "guide_link": "{term}-Leitfaden",
                },
                "example": {
                    "term": "Beispielansicht",
                    "definition": "Der Bereich für Beispiele.",
                    "guidance": "Verwende den Bildschirmnamen.",
                    "source_digest": concept_source_digest(registry["example"]),
                },
            }
        ),
        encoding="utf-8",
    )

    loc_glossary = wiki / "locales" / "de-DE" / "Glossary.md"
    assert main([], root=project) == 1
    assert not loc_glossary.exists()

    assert main(["--write"], root=project) == 0
    first_bytes = loc_glossary.read_bytes()
    content = first_bytes.decode("utf-8")
    assert content.startswith("# Glossar\n\nUnterscheidung wichtiger Begriffe.\n")
    assert "## Beispielansicht" in content
    assert "Der Bereich für Beispiele." in content
    # Missing optional example field falls back to English example
    assert "Open the example view." in content
    assert "[Beispielansicht-Leitfaden](Guide.md)" in content
    # Missing concept in partial locale falls back to English term/definition/example
    assert "## Second action" in content
    assert "Performs the second action." in content
    assert "[Second action-Leitfaden](Second.md)" in content

    # Check mode passes and repeated --write is byte-for-byte deterministic
    assert main([], root=project) == 0
    assert main(["--write"], root=project) == 0
    assert loc_glossary.read_bytes() == first_bytes

    # Stale localized glossary fails check mode without mutating disk
    loc_glossary.write_text("# Outdated\n", encoding="utf-8")
    assert main([], root=project) == 1
    assert loc_glossary.read_text(encoding="utf-8") == "# Outdated\n"

    # Resolved terms report current vs fallback status accurately
    companion = load_locale_companion(docs, "de-DE", registry)
    assert companion is not None
    resolved = resolve_locale_terms(registry, companion)
    assert resolved["example"].status == "current"
    assert resolved["example"].stale is False
    assert resolved["example"].fallback is False
    assert resolved["second_concept"].status == "fallback"
    assert resolved["second_concept"].fallback is True
    assert resolved["second_concept"].preferred_term == "Second action"


def test_english_source_edit_marks_locale_guidance_stale(project: Path) -> None:
    docs = project / "docs"
    registry = load_registry(docs)
    comp_dir = docs / "terminology"
    comp_dir.mkdir()
    (comp_dir / "de-DE.yaml").write_text(
        yaml.safe_dump(
            {
                "example": {
                    "term": "Beispielansicht",
                    "guidance": "Verwende den Bildschirmnamen.",
                    "source_digest": concept_source_digest(registry["example"]),
                }
            }
        ),
        encoding="utf-8",
    )
    assert main(["--write"], root=project) == 0
    stale_files, stale_guidance = sync_glossaries(docs, write=False)
    assert stale_files == []
    assert stale_guidance == []

    # Edit English definition -> changes source digest and flags stale guidance
    data = yaml.safe_load((docs / "terminology.yaml").read_text(encoding="utf-8"))
    data["example"]["definition"] = "Updated English definition for examples."
    (docs / "terminology.yaml").write_text(yaml.safe_dump(data), encoding="utf-8")

    # Regenerate glossaries; stale guidance is reported without failing structural validation
    assert main(["--write"], root=project) == 0
    stale_files, stale_guidance = sync_glossaries(docs, write=False)
    assert stale_files == []
    assert any("de-DE:example" in note and "source_changed" in note for note in stale_guidance)
    assert "Updated English definition for examples." in (
        docs / "wiki" / "locales" / "de-DE" / "Glossary.md"
    ).read_text(encoding="utf-8")

    # Missing source_digest is also flagged as stale
    (comp_dir / "de-DE.yaml").write_text(
        yaml.safe_dump({"example": {"term": "Beispielansicht"}}),
        encoding="utf-8",
    )
    assert main(["--write"], root=project) == 0
    _, missing_digest_notes = sync_glossaries(docs, write=False)
    assert any("missing_source_digest" in note for note in missing_digest_notes)


@pytest.mark.parametrize(
    "payload",
    [
        {"unknown_concept": {"term": "Unbekannt"}},
        {"example": {"term": ""}},
        {"example": {"term": "Beispielansicht", "unknown_field": "bad"}},
        {"example": {"term": "Beispielansicht", "source_digest": "not-a-digest"}},
        {"example": {"term": "Beispielansicht", "avoid": ["BEISPIELANSICHT"]}},
        {"_glossary": {"guide_link": "Missing placeholder"}, "example": {"term": "Beispiel"}},
        {"_glossary": {"title": "Only chrome"}},
    ],
)
def test_invalid_companion_rejected_without_overwriting_glossaries(
    project: Path, payload: dict
) -> None:
    docs = project / "docs"
    assert main(["--write"], root=project) == 0
    en_page = docs / "wiki" / "Glossary.md"
    en_original = en_page.read_bytes()

    comp_dir = docs / "terminology"
    comp_dir.mkdir(exist_ok=True)
    (comp_dir / "de-DE.yaml").write_text(yaml.safe_dump(payload), encoding="utf-8")

    assert main(["--write"], root=project) == 1
    assert en_page.read_bytes() == en_original
    assert not (docs / "wiki" / "locales" / "de-DE" / "Glossary.md").exists()


def test_companion_containment_and_filename_validation(project: Path) -> None:
    docs = project / "docs"
    comp_dir = docs / "terminology"
    comp_dir.mkdir()

    # Reject en-US.yaml inside docs/terminology/
    (comp_dir / "en-US.yaml").write_text(
        yaml.safe_dump({"example": {"term": "Example"}}), encoding="utf-8"
    )
    assert main([], root=project) == 1
    (comp_dir / "en-US.yaml").unlink()

    # Reject non-YAML file
    (comp_dir / "notes.txt").write_text("hi", encoding="utf-8")
    assert main([], root=project) == 1
    (comp_dir / "notes.txt").unlink()

    # Reject symlink escaping docs/terminology/
    outside = project / "outside.yaml"
    outside.write_text(yaml.safe_dump({"example": {"term": "Escaped"}}), encoding="utf-8")
    (comp_dir / "de-DE.yaml").symlink_to(outside)
    assert main(["--write"], root=project) == 1
    (comp_dir / "de-DE.yaml").unlink()

    # Reject symlink escaping docs/wiki/locales/<locale>/Glossary.md
    (comp_dir / "de-DE.yaml").write_text(
        yaml.safe_dump({"example": {"term": "Beispielansicht"}}), encoding="utf-8"
    )
    out_dir = docs / "wiki" / "locales" / "de-DE"
    out_dir.mkdir(parents=True)
    secret = project / "secret.md"
    secret.write_text("keep untouched", encoding="utf-8")
    (out_dir / "Glossary.md").symlink_to(secret)
    assert main(["--write"], root=project) == 1
    assert secret.read_text(encoding="utf-8") == "keep untouched"


def test_audit_cli_prints_stale_guidance_to_stderr(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    docs = project / "docs"
    comp_dir = docs / "terminology"
    comp_dir.mkdir()
    (comp_dir / "de-DE.yaml").write_text(
        yaml.safe_dump({"example": {"term": "Beispielansicht"}}),
        encoding="utf-8",
    )
    assert main(["--write", "--audit"], root=project) == 0
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "de-DE:example" in captured.err
    assert "missing_source_digest" in captured.err


def test_localized_glossary_intro_wraps_to_100_chars(project: Path) -> None:
    docs = project / "docs"
    registry = load_registry(docs)
    comp_dir = docs / "terminology"
    comp_dir.mkdir()
    long_intro = (
        "This localized glossary introduction intentionally exceeds one hundred characters so that "
        "the renderer wraps it cleanly for Markdown line length checks."
    )
    (comp_dir / "de-DE.yaml").write_text(
        yaml.safe_dump(
            {
                "_glossary": {"intro": long_intro},
                "example": {
                    "term": "Beispielansicht",
                    "source_digest": concept_source_digest(registry["example"]),
                },
            }
        ),
        encoding="utf-8",
    )
    assert main(["--write"], root=project) == 0
    content = (docs / "wiki" / "locales" / "de-DE" / "Glossary.md").read_text(encoding="utf-8")
    assert all(len(line) <= 100 for line in content.splitlines())
    assert "This localized glossary introduction" in content


def test_atomic_write_sets_default_0644_and_preserves_existing_mode(project: Path) -> None:
    page = project / "docs" / "wiki" / "Glossary.md"
    assert main(["--write"], root=project) == 0
    assert stat.S_IMODE(page.stat().st_mode) == 0o644

    page.chmod(0o640)
    page.write_text("stale\n", encoding="utf-8")
    assert main(["--write"], root=project) == 0
    assert stat.S_IMODE(page.stat().st_mode) == 0o640


@pytest.mark.parametrize("bad_yaml", ["[a, b]: 1\n", "{a: 1}: 2\n"])
def test_unhashable_yaml_key_raises_value_error(
    project: Path, bad_yaml: str, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(ValueError, match="Unhashable key"):
        yaml.load(bad_yaml, Loader=RegistryLoader)

    (project / "docs" / "terminology.yaml").write_text(bad_yaml, encoding="utf-8")
    assert main([], root=project) == 1
    assert "Unhashable key" in capsys.readouterr().err


def test_orphaned_localized_glossary_reported_and_removed(project: Path) -> None:
    docs = project / "docs"
    assert main(["--write"], root=project) == 0
    orphan_dir = docs / "wiki" / "locales" / "fr-FR"
    orphan_dir.mkdir(parents=True)
    orphan_glossary = orphan_dir / "Glossary.md"
    orphan_glossary.write_text("# Orphan\n", encoding="utf-8")
    unrelated_page = orphan_dir / "Guide.md"
    unrelated_page.write_text("# Guide\n", encoding="utf-8")

    # Full check mode reports orphan without removing it
    stale_files, _ = sync_glossaries(docs, write=False)
    assert stale_files == [orphan_glossary.resolve()]
    assert main([], root=project) == 1
    assert orphan_glossary.exists()

    # Scoped --locale check detects orphan without removing it
    assert main(["--locale", "fr-FR"], root=project) == 1
    assert orphan_glossary.exists()

    # Write mode removes orphan glossary while preserving unrelated locale pages
    assert main(["--write"], root=project) == 0
    assert not orphan_glossary.exists()
    assert unrelated_page.read_text(encoding="utf-8") == "# Guide\n"
    assert main([], root=project) == 0

    # Scoped --locale --write also removes orphan glossary
    orphan_glossary.write_text("# Orphan again\n", encoding="utf-8")
    assert main(["--write", "--locale", "fr-FR"], root=project) == 0
    assert not orphan_glossary.exists()
    assert unrelated_page.exists()
