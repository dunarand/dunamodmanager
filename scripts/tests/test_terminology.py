"""Contracts for glossary generation and terminology review."""

from pathlib import Path

import pytest
import yaml

from scripts.terminology import main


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
