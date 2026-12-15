"""Unit tests for the scripts/i18n.py translation tooling."""

import argparse
import errno
import json
import sys
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import i18n  # noqa: E402


def catalog_source(tmp_path: Path, values: dict, source: str) -> tuple[Path, Path]:
    catalog = tmp_path / "catalog.json"
    catalog.write_text(json.dumps(values), encoding="utf-8")
    src = tmp_path / "source"
    src.mkdir()
    (src / "view.py").write_text(source, encoding="utf-8")
    return catalog, src


@pytest.fixture
def split_catalog_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, Path, Path]:
    master, src = catalog_source(tmp_path, {"ui": {"label": "Label"}}, 'translate("ui.label")')
    plugin_master = tmp_path / "game_plugins" / "en-US.json"
    plugin_master.parent.mkdir()
    plugin_master.write_text('{"ui":{"question":"What happened to {mod_name}?"}}', encoding="utf-8")
    plugin = src / "configs" / "plugins" / "test_game"
    plugin.mkdir(parents=True)
    (plugin / "troubleshoot.yaml").write_text(
        "steps:\n  start:\n    title: 'i18n:ui.question'\n", encoding="utf-8"
    )
    monkeypatch.setattr(i18n, "DEFAULT_CATALOG", master)
    monkeypatch.setattr(i18n, "DEFAULT_PLUGIN_CATALOG", plugin_master)
    return master, plugin_master, src


@pytest.mark.parametrize(
    ("plugin_text", "error"),
    [
        (None, "Catalog file not found"),
        ('{"ui":{}}', "Missing translation key 'ui.question'"),
        ('{"ui":{"question":"Check {log."}}', "Invalid format template"),
        ('{"ui":{"question":{"other":"Check logs."}}}', "YAML display text requires a string"),
        ('{"ui":{"question":null}}', "Catalog value must be a string or plural object"),
        ('{"ui":{"question":"Question","unused":"Text"}}', "✗ ui.unused"),
        ('{"ui":{"question":"Question","label":"Duplicate"}}', "Duplicate catalog key 'ui.label'"),
        (
            '{"ui":{"question":"Question","label":{"nested":"Text"}}}',
            "conflicts with 'ui.label.nested'",
        ),
        (
            '{"ui":{"question":"Question","question":"Duplicate"}}',
            "Duplicate JSON property 'question'",
        ),
    ],
)
def test_audit_rejects_invalid_plugin_master(
    split_catalog_source: tuple[Path, Path, Path],
    capsys: pytest.CaptureFixture[str],
    plugin_text: str | None,
    error: str,
) -> None:
    _, plugin_master, src = split_catalog_source
    if plugin_text is None:
        plugin_master.unlink()
    else:
        plugin_master.write_text(plugin_text, encoding="utf-8")

    assert i18n.main(["audit", "--strict", "--path", str(src)]) == 1
    assert error in capsys.readouterr().err


def test_audit_checks_both_catalogs_for_the_same_locale(
    split_catalog_source: tuple[Path, Path, Path],
    capsys: pytest.CaptureFixture[str],
) -> None:
    master, plugin_master, src = split_catalog_source
    (master.parent / "fr-FR.json").write_text('{"ui":{"label":"Libellé"}}', encoding="utf-8")
    plugin_locale = plugin_master.with_name("fr-FR.json")
    plugin_locale.write_text('{"ui":{"question":"Que s’est-il passé?"}}', encoding="utf-8")
    command = ["audit", "--strict", "--path", str(src)]
    assert i18n.main(command) == 0
    assert "Additional Locales:        PASSED" in capsys.readouterr().out

    plugin_locale.write_text('{"ui":{"label":"Doublon"}}', encoding="utf-8")
    assert i18n.main(command) == 1
    assert "Duplicate catalog key 'ui.label'" in capsys.readouterr().err


def test_troubleshooting_yaml_keys_are_verified_and_count_as_used(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    catalog, src = catalog_source(tmp_path, {"ui": {"question": "What happened?"}}, "pass")
    plugin = src / "configs" / "plugins" / "test_game"
    plugin.mkdir(parents=True)
    (plugin / "troubleshoot.yaml").write_text(
        "steps:\n  start:\n    title: 'i18n:ui.question'\n"
        "    options:\n      - label: 'i18n:ui.missing_answer'\n",
        encoding="utf-8",
    )

    assert not i18n.find_orphan_keys(src, catalog)
    assert i18n.main(["--file", str(catalog), "validate", "--path", str(src), "--check-code"]) == 1
    assert "ui.missing_answer" in capsys.readouterr().err


@pytest.mark.parametrize(
    "source",
    [
        'translate("ui.active"',
        "def render(key): return translate(key)",
        'translate(f"ui.{name}")',
        "def render(prefix, suffix): return translate(prefix + suffix)",
    ],
)
def test_prune_refuses_incomplete_analysis(tmp_path: Path, source: str) -> None:
    catalog, src = catalog_source(tmp_path, {"ui": {"active": "Still used"}}, source)
    original = catalog.read_bytes()
    assert (
        i18n.main(
            [
                "--file",
                str(catalog),
                "find-orphans",
                "--path",
                str(src),
                "--prune",
                "--prune-key",
                "ui.active",
            ]
        )
        == 1
    )
    assert catalog.read_bytes() == original
    assert not list(tmp_path.glob("*.bak"))


@pytest.mark.parametrize("empty", [False, True])
def test_prune_refuses_missing_or_empty_source(tmp_path: Path, empty: bool) -> None:
    catalog = tmp_path / "catalog.json"
    catalog.write_text('{"ui":{"active":"Still used"}}', encoding="utf-8")
    original = catalog.read_bytes()
    src = tmp_path / "source"
    if empty:
        src.mkdir()
    assert (
        i18n.main(
            [
                "--file",
                str(catalog),
                "find-orphans",
                "--path",
                str(src),
                "--prune",
                "--prune-key",
                "ui.active",
            ]
        )
        == 1
    )
    assert catalog.read_bytes() == original


def test_prune_and_json_are_not_silently_combined(tmp_path: Path) -> None:
    catalog, src = catalog_source(tmp_path, {"ui": {"old": "Old"}}, "pass")
    original = catalog.read_bytes()
    with pytest.raises(SystemExit) as exc:
        i18n.main(
            [
                "--file",
                str(catalog),
                "find-orphans",
                "--path",
                str(src),
                "--json",
                "--prune",
                "--prune-key",
                "ui.old",
            ]
        )
    assert exc.value.code == 2
    assert catalog.read_bytes() == original


def test_prune_requires_reviewed_keys_and_preserves_exact_backup(tmp_path: Path) -> None:
    catalog, src = catalog_source(
        tmp_path,
        {"ui": {"active": "Used", "old": "Old", "retained": "Review separately"}},
        'translate("ui.active")',
    )
    original = catalog.read_bytes()
    command = ["--file", str(catalog), "find-orphans", "--path", str(src), "--prune"]
    assert i18n.main(command) == 1
    assert catalog.read_bytes() == original
    assert i18n.main([*command, "--prune-key", "ui.active"]) == 1
    assert catalog.read_bytes() == original
    assert i18n.main([*command, "--prune-key", "ui.old"]) == 0
    assert i18n.load_catalog(catalog) == {"ui": {"active": "Used", "retained": "Review separately"}}
    backups = list(tmp_path.glob("catalog.json.*.bak"))
    assert len(backups) == 1
    assert backups[0].read_bytes() == original


def test_prune_save_failure_keeps_catalog_and_recovery_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    catalog, src = catalog_source(
        tmp_path, {"ui": {"active": "Used", "old": "Old"}}, 'translate("ui.active")'
    )
    original = catalog.read_bytes()

    def disk_full(*args: object) -> None:
        raise OSError(errno.ENOSPC, "disk full")

    monkeypatch.setattr(i18n, "save_catalog_atomic", disk_full)
    assert (
        i18n.main(
            [
                "--file",
                str(catalog),
                "find-orphans",
                "--path",
                str(src),
                "--prune",
                "--prune-key",
                "ui.old",
            ]
        )
        == 1
    )
    assert catalog.read_bytes() == original
    backups = list(tmp_path.glob("catalog.json.*.bak"))
    assert len(backups) == 1 and backups[0].read_bytes() == original


def test_unreadable_source_is_a_scan_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    catalog, src = catalog_source(tmp_path, {"ui": {"active": "Used"}}, 'translate("ui.active")')
    original_read = Path.read_text

    def read(path: Path, encoding: str | None = None, errors: str | None = None) -> str:
        if path == src / "view.py":
            raise PermissionError(errno.EACCES, "permission denied")
        return original_read(path, encoding=encoding, errors=errors)

    monkeypatch.setattr(Path, "read_text", read)
    assert (
        i18n.main(
            [
                "--file",
                str(catalog),
                "find-orphans",
                "--path",
                str(src),
                "--prune",
                "--prune-key",
                "ui.active",
            ]
        )
        == 1
    )
    assert i18n.load_catalog(catalog) == {"ui": {"active": "Used"}}


@pytest.mark.parametrize("template", ["}{", "{name", "{name!x}", "{name[}"])
def test_invalid_format_grammar_fails(tmp_path: Path, template: str) -> None:
    catalog, src = catalog_source(
        tmp_path, {"ui": {"label": template}}, 'translate("ui.label", name=name)'
    )
    assert i18n.main(["--file", str(catalog), "validate", "--no-check-code"]) == 1
    count, issues = i18n.check_translation_contracts(src, catalog)
    assert count > 0 and any("INVALID-FORMAT" in issue for issue in issues)


@pytest.mark.parametrize(
    ("template", "arguments"),
    [
        ("{name:{width}}", "name=name, width=width"),
        ("{user.name}", "user=user"),
        ("{data[key]}", "data=data"),
        ("{{literal}} {name!r}", "name=name"),
    ],
)
def test_valid_python_format_contracts(tmp_path: Path, template: str, arguments: str) -> None:
    catalog, src = catalog_source(
        tmp_path, {"ui": {"label": template}}, f'translate("ui.label", {arguments})'
    )
    assert i18n.main(["--file", str(catalog), "validate", "--no-check-code"]) == 0
    assert i18n.check_translation_contracts(src, catalog) == (0, [])


def test_annotations_do_not_override_static_missing_key(tmp_path: Path) -> None:
    catalog, src = catalog_source(
        tmp_path, {"ui": {"present": "Present"}}, 'translate("ui.missing")  # i18n-keys: ui.present'
    )
    assert i18n.main(["--file", str(catalog), "validate", "--path", str(src), "--strict"]) == 1


def test_annotation_resolves_genuinely_dynamic_key(tmp_path: Path) -> None:
    catalog, src = catalog_source(
        tmp_path,
        {"ui": {"present": "Present"}},
        "def render(key):\n    return translate(key)  # i18n-keys: ui.present",
    )
    assert i18n.main(["--file", str(catalog), "validate", "--path", str(src), "--strict"]) == 0
    assert i18n.find_orphan_keys(src, catalog, require_complete=True) == []


def test_coordinate_translate_is_not_a_translation_reference(tmp_path: Path) -> None:
    catalog, src = catalog_source(
        tmp_path,
        {"ui": {"present": "Present"}},
        'ctx.translate(dest_x, dest_y)\ntranslate("ui.present")',
    )
    assert i18n.main(["--file", str(catalog), "audit", "--path", str(src), "--strict"]) == 0
    references = i18n.extract_code_references(src, {"ui.present"})
    assert [(ref.key, ref.func_name) for ref in references] == [("ui.present", "translate")]


@pytest.mark.parametrize(
    "source",
    [
        'self.translate("ui.missing")',
        "def render(key):\n    return self.translate(key)",
        "import dunamodmanager.core.i18n as messages\ndef render(key):\n    return messages.translate(key)",
        "from dunamodmanager.core import i18n as messages\ndef render(key):\n    return messages.translate(key)",
        'from dunamodmanager.core.i18n import translate as tr\ntr("ui.missing")',
    ],
)
def test_real_translator_calls_remain_checked(tmp_path: Path, source: str) -> None:
    catalog, src = catalog_source(tmp_path, {"ui": {"present": "Present"}}, source)
    assert i18n.main(["--file", str(catalog), "validate", "--path", str(src), "--strict"]) == 1


@pytest.mark.parametrize("template", ["{data[]}", "{user..name}", "{data[key]suffix}"])
def test_invalid_format_field_access_is_rejected(tmp_path: Path, template: str) -> None:
    catalog, _ = catalog_source(tmp_path, {"ui": {"label": template}}, "pass")
    assert i18n.main(["--file", str(catalog), "validate", "--no-check-code"]) == 1


@pytest.mark.parametrize(
    "expression",
    [
        'f"Delete {format_name(name)} selected files"',
        "f\"Delete {translate('ui.name')} selected files\"",
    ],
)
def test_formatting_or_translation_interpolation_does_not_hide_prose(
    tmp_path: Path, expression: str, capsys: pytest.CaptureFixture[str]
) -> None:
    catalog, src = catalog_source(
        tmp_path, {"ui": {"name": "Name"}}, f"Gtk.Label(label={expression})"
    )
    assert i18n.main(["--file", str(catalog), "audit", "--path", str(src), "--strict"]) == 1
    output = capsys.readouterr()
    assert "view.py:1:" in output.err and "Delete" in output.err


@pytest.mark.parametrize(
    "template", ["<b>Open", "<b>Open</i>", "<unknown>Open</unknown>", "<b>Fish & chips</b>"]
)
def test_invalid_markup_fails_contracts(tmp_path: Path, template: str) -> None:
    catalog, src = catalog_source(
        tmp_path, {"ui": {"label": template}}, 'translate_markup("ui.label")'
    )
    count, issues = i18n.check_translation_contracts(src, catalog)
    assert count > 0 and any("INVALID-MARKUP" in issue for issue in issues)


def test_valid_markup_and_plain_comparisons(tmp_path: Path) -> None:
    catalog, src = catalog_source(
        tmp_path,
        {"ui": {"label": '<span weight="bold">Open &amp; save</span>', "plain": "Under < 5"}},
        'translate_markup("ui.label")\ntranslate("ui.plain")',
    )
    assert i18n.check_translation_contracts(src, catalog) == (0, [])


def test_external_catalog_mutations_report_committed_success(tmp_path: Path) -> None:
    catalog = tmp_path / "external.json"
    catalog.write_text("{}", encoding="utf-8")
    assert i18n.main(["--file", str(catalog), "set", "ui.label", "New"]) == 0
    assert i18n.load_catalog(catalog) == {"ui": {"label": "New"}}
    assert i18n.main(["--file", str(catalog), "merge", "ui", '{"other":"Other"}']) == 0
    assert i18n.load_catalog(catalog) == {"ui": {"label": "New", "other": "Other"}}
    assert i18n.main(["--file", str(catalog), "delete", "ui.label"]) == 0
    assert i18n.load_catalog(catalog) == {"ui": {"other": "Other"}}


@pytest.fixture
def temp_catalog(tmp_path: Path) -> Path:
    cat = tmp_path / "test_catalog.json"
    data = {
        "ui": {
            "common": {
                "btn_cancel": "Cancel",
                "btn_save": "Save",
                "items_count": {
                    "zero": "No items",
                    "one": "1 item",
                    "other": "{count} items",
                },
            },
            "preferences": {
                "title": "Preferences",
            },
        }
    }
    cat.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return cat


def test_get_nested(temp_catalog: Path) -> None:
    data = i18n.load_catalog(temp_catalog)
    assert i18n.get_nested(data, "ui.common.btn_cancel") == "Cancel"
    assert i18n.get_nested(data, "ui.preferences.title") == "Preferences"
    assert i18n.get_nested(data, "ui.nonexistent") is None
    assert i18n.get_nested(data, "ui.common.btn_cancel.sub") is None


def test_set_nested(temp_catalog: Path) -> None:
    data = i18n.load_catalog(temp_catalog)
    i18n.set_nested(data, "ui.offsite.title", "Offsite Mods")
    assert i18n.get_nested(data, "ui.offsite.title") == "Offsite Mods"

    i18n.set_nested(data, "ui.common.btn_cancel", "Abort")
    assert i18n.get_nested(data, "ui.common.btn_cancel") == "Abort"


def test_delete_nested(temp_catalog: Path) -> None:
    data = i18n.load_catalog(temp_catalog)
    assert i18n.delete_nested(data, "ui.preferences.title") is True
    assert i18n.get_nested(data, "ui.preferences.title") is None
    assert "preferences" not in data["ui"]
    assert i18n.delete_nested(data, "ui.nonexistent") is False


def test_deep_merge(temp_catalog: Path) -> None:
    data = i18n.load_catalog(temp_catalog)
    incoming = {
        "btn_delete": "Delete",
        "nested": {"key": "value"},
    }
    i18n.deep_merge(data["ui"]["common"], incoming)
    assert i18n.get_nested(data, "ui.common.btn_delete") == "Delete"
    assert i18n.get_nested(data, "ui.common.btn_save") == "Save"
    assert i18n.get_nested(data, "ui.common.nested.key") == "value"


def test_flatten_catalog(temp_catalog: Path) -> None:
    data = i18n.load_catalog(temp_catalog)
    flattened = dict(i18n.flatten_catalog(data))
    assert flattened["ui.common.btn_cancel"] == "Cancel"
    assert flattened["ui.preferences.title"] == "Preferences"
    assert isinstance(flattened["ui.common.items_count"], dict)


def test_atomic_save_and_reload(temp_catalog: Path) -> None:
    data = i18n.load_catalog(temp_catalog)
    i18n.set_nested(data, "ui.new_section.key", "value")
    i18n.save_catalog_atomic(temp_catalog, data)

    reloaded = i18n.load_catalog(temp_catalog)
    assert i18n.get_nested(reloaded, "ui.new_section.key") == "value"


def test_cmd_search(temp_catalog: Path, capsys: pytest.CaptureFixture[str]) -> None:
    args = argparse.Namespace(
        file=str(temp_catalog),
        query="cancel",
        scope="all",
        limit=10,
    )
    code = i18n.cmd_search(args)
    assert code == 0
    captured = capsys.readouterr()
    assert "ui.common.btn_cancel" in captured.out
    assert "Cancel" in captured.out


def test_cmd_validate(temp_catalog: Path, capsys: pytest.CaptureFixture[str]) -> None:
    args = argparse.Namespace(
        file=str(temp_catalog),
        check_code=False,
    )
    code = i18n.cmd_validate(args)
    assert code == 0
    captured = capsys.readouterr()
    assert "Translation catalog is valid" in captured.out


def test_cmd_audit_clean(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    catalog_path = tmp_path / "cat.json"
    catalog_path.write_text(
        json.dumps({"ui": {"valid_key": "Valid text"}}),
        encoding="utf-8",
    )
    gui_dir = tmp_path / "gui"
    gui_dir.mkdir()
    code_file = gui_dir / "app.py"
    code_file.write_text('translate("ui.valid_key")', encoding="utf-8")

    args = argparse.Namespace(
        file=str(catalog_path),
        path=str(tmp_path),
        strict=False,
    )
    ret = i18n.cmd_audit(args)
    assert ret == 0
    captured = capsys.readouterr()
    assert "Audit Summary" in captured.out


@pytest.mark.parametrize(
    ("locale_data", "status", "translated", "untranslated", "missing", "extra"),
    [
        ({"ui": {"label": "Label", "title": "Title"}}, "0.0%", 0, 2, 0, 0),
        ({"ui": {"label": "Libellé", "obsolete": "Obsolète"}}, "50.0%", 1, 0, 1, 1),
        (
            {"ui": {"label": "Libellé", "title": "Titre", "obsolete": "Obsolète"}},
            "COMPLETE",
            2,
            0,
            0,
            1,
        ),
    ],
)
def test_status_counts_only_translated_master_keys(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    locale_data: dict,
    status: str,
    translated: int,
    untranslated: int,
    missing: int,
    extra: int,
) -> None:
    master = tmp_path / "en-US.json"
    master.write_text('{"ui":{"label":"Label","title":"Title"}}', encoding="utf-8")
    (tmp_path / "fr-FR.json").write_text(json.dumps(locale_data), encoding="utf-8")

    assert i18n.main(["--file", str(master), "status", "fr-FR", "--verbose"]) == 0
    output = capsys.readouterr().out
    assert f"Locale: fr-FR [{status}]" in output
    assert f"Translated: {translated} / 2 keys" in output
    assert f"Untranslated: {untranslated} keys" in output
    assert f"Missing:    {missing} keys" in output
    assert f"Extra:      {extra} keys" in output
    if extra:
        assert "Extra keys:\n    - ui.obsolete" in output


def test_status_fails_for_missing_locale(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    master = tmp_path / "en-US.json"
    master.write_text('{"label":"Label"}', encoding="utf-8")

    assert i18n.main(["--file", str(master), "status", "fr-FR"]) == 1
    assert "Locale catalog not found:" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("locale_data", "key_error"),
    [
        ({"count": {"other": "{count} éléments"}}, None),
        ({"typo": "Texte"}, "'ui.typo' is absent from the master catalog"),
        ({"label": {"other": "Libellé"}}, "'ui.label' expects a string"),
        ({"count": "{count} éléments"}, "'ui.count' expects a plural object"),
        (
            {"count": {"few": "{count} éléments"}},
            "'ui.count' plural object is missing the 'other' variant",
        ),
        ({"count": {}}, "'ui.count' plural object is missing the 'other' variant"),
    ],
)
def test_audit_checks_community_catalog_against_master(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    locale_data: dict,
    key_error: str | None,
) -> None:
    master = tmp_path / "en-US.json"
    master.write_text(
        '{"ui":{"label":"Label","count":{"one":"{count} item","other":"{count} items"}}}',
        encoding="utf-8",
    )
    (tmp_path / "fr-FR.json").write_text(json.dumps({"ui": locale_data}), encoding="utf-8")
    src = tmp_path / "source"
    src.mkdir()
    (src / "view.py").write_text(
        'translate("ui.label")\ntranslate_plural("ui.count", count=2)\n', encoding="utf-8"
    )
    monkeypatch.setattr(i18n, "DEFAULT_CATALOG", master)
    plugin_master = tmp_path / "game_plugins" / "en-US.json"
    plugin_master.parent.mkdir()
    plugin_master.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(i18n, "DEFAULT_PLUGIN_CATALOG", plugin_master)

    assert i18n.main(["audit", "--strict", "--path", str(src)]) == int(key_error is not None)
    captured = capsys.readouterr()
    if key_error is None:
        assert "Additional Locales:        PASSED" in captured.out
    else:
        assert any("fr-FR.json" in line and key_error in line for line in captured.err.splitlines())


@pytest.mark.parametrize("strict", [False, True])
@pytest.mark.parametrize("broken_kind", ["syntax", "unreadable"])
def test_hardcoded_lint_reports_incomplete_scans(
    tmp_path, monkeypatch, capsys, strict, broken_kind
):
    valid = tmp_path / "valid.py"
    valid.write_text('widget.set_label("A visible untranslated label")\n')
    broken = tmp_path / "broken.py"
    broken.write_text("broken = (\n")
    if broken_kind == "unreadable":
        read_text = Path.read_text

        def read(self, *args, **kwargs):
            if self == broken:
                raise PermissionError(errno.EACCES, "Permission denied", str(self))
            return read_text(self, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", read)

    args = ["lint-hardcoded", "--path", str(tmp_path), *(["--strict"] if strict else [])]
    assert i18n.main(args) == int(strict)
    output = capsys.readouterr()
    assert "scan incomplete (1 file checked, 1 error)" in output.err
    expected = f"{broken}:1:" if broken_kind == "syntax" else f"{broken}: error:"
    assert expected in output.err
    assert f"{valid}:1: warning" in output.err
    assert "Zero untranslated" not in output.out


def test_hardcoded_lint_reports_a_clean_valid_file(tmp_path, capsys):
    target = tmp_path / "view.py"
    target.write_text('widget.set_label(translate("ui.example"))\n')
    assert i18n.main(["lint-hardcoded", "--path", str(target), "--strict"]) == 0
    assert "1 file checked" in capsys.readouterr().out


def test_catalog_syntax_diagnostic_includes_path_line_and_column(tmp_path, capsys):
    catalog = tmp_path / "catalog.json"
    catalog.write_text('{\n  "broken": ,\n}\n')
    assert i18n.main(["--file", str(catalog), "validate"]) == 1
    assert f"{catalog}:2:13: error:" in capsys.readouterr().err
