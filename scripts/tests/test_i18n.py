"""Unit tests for the scripts/i18n.py translation tooling."""

import argparse
import errno
import json
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.i18n_tools import audit, catalog_commands, cli, references, validation
from scripts.i18n_tools import catalog as catalogs


def test_catalog_operations_available_to_script_consumers(tmp_path: Path) -> None:
    import i18n

    path = tmp_path / "messages.json"
    data = i18n.load_catalog(path)
    i18n.set_nested(data, "ui.open", "Open")
    i18n.deep_merge(data, {"ui": {"close": "Close"}})
    assert i18n.get_nested(data, "ui.open") == "Open"
    assert i18n.delete_nested(data, "ui.open")
    i18n.save_catalog_atomic(path, data)
    assert dict(i18n.flatten_catalog(i18n.load_catalog(path))) == {"ui.close": "Close"}


def test_catalog_cli_from_outside_checkout(tmp_path: Path) -> None:
    script = Path(__file__).resolve().parents[1] / "i18n.py"
    command = [sys.executable, "-I", str(script), "--file", "messages.json"]
    subprocess.run([*command, "set", "ui.open", "Open"], cwd=tmp_path, check=True)
    path = tmp_path / "messages.json"
    assert json.loads(path.read_text(encoding="utf-8")) == {"ui": {"open": "Open"}}

    invalid = subprocess.run(
        [*command, "set", "ui.open", "{", "--json"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )
    assert invalid.returncode == 1
    assert "Error parsing JSON" in invalid.stderr
    assert json.loads(path.read_text(encoding="utf-8")) == {"ui": {"open": "Open"}}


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
    monkeypatch.setattr(catalogs, "DEFAULT_CATALOG", master)
    monkeypatch.setattr(catalogs, "DEFAULT_PLUGIN_CATALOG", plugin_master)
    return master, plugin_master, src


@pytest.mark.parametrize(
    ("plugin_text", "error"),
    [
        (None, "Missing translation key 'ui.question'"),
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

    assert cli.main(["audit", "--strict", "--path", str(src)]) == 1
    assert error in capsys.readouterr().err


def test_audit_checks_both_catalogs_for_the_same_locale(
    split_catalog_source: tuple[Path, Path, Path],
    capsys: pytest.CaptureFixture[str],
) -> None:
    master, plugin_master, src = split_catalog_source
    (master.parent / "fr-FR.json").write_text('{"ui":{"label":"Libellé"}}', encoding="utf-8")
    plugin_locale = plugin_master.with_name("fr-FR.json")
    plugin_locale.write_text(
        '{"ui":{"question":"Que s’est-il passé avec {mod_name}?"}}', encoding="utf-8"
    )
    command = ["audit", "--strict", "--path", str(src)]
    assert cli.main(command) == 0
    assert "Additional Locales:        PASSED" in capsys.readouterr().out

    plugin_locale.write_text('{"ui":{"label":"Doublon"}}', encoding="utf-8")
    assert cli.main(command) == 1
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

    assert not references.find_orphan_keys(src, catalog)
    assert cli.main(["--file", str(catalog), "validate", "--path", str(src), "--check-code"]) == 1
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
        cli.main(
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
        cli.main(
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
        cli.main(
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
    assert cli.main(command) == 1
    assert catalog.read_bytes() == original
    assert cli.main([*command, "--prune-key", "ui.active"]) == 1
    assert catalog.read_bytes() == original
    assert cli.main([*command, "--prune-key", "ui.old"]) == 0
    assert catalogs.load_catalog(catalog) == {
        "ui": {"active": "Used", "retained": "Review separately"}
    }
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

    monkeypatch.setattr(catalogs, "save_catalog_atomic", disk_full)
    assert (
        cli.main(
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
        cli.main(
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
    assert catalogs.load_catalog(catalog) == {"ui": {"active": "Used"}}


@pytest.mark.parametrize("template", ["}{", "{name", "{name!x}", "{name[}"])
def test_invalid_format_grammar_fails(tmp_path: Path, template: str) -> None:
    catalog, src = catalog_source(
        tmp_path, {"ui": {"label": template}}, 'translate("ui.label", name=name)'
    )
    assert cli.main(["--file", str(catalog), "validate", "--no-check-code"]) == 1
    count, issues = validation.check_translation_contracts(src, catalog)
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
    assert cli.main(["--file", str(catalog), "validate", "--no-check-code"]) == 0
    assert validation.check_translation_contracts(src, catalog) == (0, [])


def test_annotations_do_not_override_static_missing_key(tmp_path: Path) -> None:
    catalog, src = catalog_source(
        tmp_path, {"ui": {"present": "Present"}}, 'translate("ui.missing")  # i18n-keys: ui.present'
    )
    assert cli.main(["--file", str(catalog), "validate", "--path", str(src), "--strict"]) == 1


def test_annotation_resolves_genuinely_dynamic_key(tmp_path: Path) -> None:
    catalog, src = catalog_source(
        tmp_path,
        {"ui": {"present": "Present"}},
        "def render(key):\n    return translate(key)  # i18n-keys: ui.present",
    )
    assert cli.main(["--file", str(catalog), "validate", "--path", str(src), "--strict"]) == 0
    assert references.find_orphan_keys(src, catalog, require_complete=True) == []


def test_coordinate_translate_is_not_a_translation_reference(tmp_path: Path) -> None:
    catalog, src = catalog_source(
        tmp_path,
        {"ui": {"present": "Present"}},
        'ctx.translate(dest_x, dest_y)\ntranslate("ui.present")',
    )
    assert cli.main(["--file", str(catalog), "audit", "--path", str(src), "--strict"]) == 0
    refs = references.extract_code_references(src, {"ui.present"})
    assert [(ref.key, ref.func_name) for ref in refs] == [("ui.present", "translate")]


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
    assert cli.main(["--file", str(catalog), "validate", "--path", str(src), "--strict"]) == 1


@pytest.mark.parametrize("template", ["{data[]}", "{user..name}", "{data[key]suffix}"])
def test_invalid_format_field_access_is_rejected(tmp_path: Path, template: str) -> None:
    catalog, _ = catalog_source(tmp_path, {"ui": {"label": template}}, "pass")
    assert cli.main(["--file", str(catalog), "validate", "--no-check-code"]) == 1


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
    assert cli.main(["--file", str(catalog), "audit", "--path", str(src), "--strict"]) == 1
    output = capsys.readouterr()
    assert "view.py:1:" in output.err and "Delete" in output.err


@pytest.mark.parametrize(
    "template", ["<b>Open", "<b>Open</i>", "<unknown>Open</unknown>", "<b>Fish & chips</b>"]
)
def test_invalid_markup_fails_contracts(tmp_path: Path, template: str) -> None:
    catalog, src = catalog_source(
        tmp_path, {"ui": {"label": template}}, 'translate_markup("ui.label")'
    )
    count, issues = validation.check_translation_contracts(src, catalog)
    assert count > 0 and any("INVALID-MARKUP" in issue for issue in issues)


def test_valid_markup_and_plain_comparisons(tmp_path: Path) -> None:
    catalog, src = catalog_source(
        tmp_path,
        {"ui": {"label": '<span weight="bold">Open &amp; save</span>', "plain": "Under < 5"}},
        'translate_markup("ui.label")\ntranslate("ui.plain")',
    )
    assert validation.check_translation_contracts(src, catalog) == (0, [])


def test_external_catalog_mutations_report_committed_success(tmp_path: Path) -> None:
    catalog = tmp_path / "external.json"
    catalog.write_text("{}", encoding="utf-8")
    assert cli.main(["--file", str(catalog), "set", "ui.label", "New"]) == 0
    assert catalogs.load_catalog(catalog) == {"ui": {"label": "New"}}
    assert cli.main(["--file", str(catalog), "merge", "ui", '{"other":"Other"}']) == 0
    assert catalogs.load_catalog(catalog) == {"ui": {"label": "New", "other": "Other"}}
    assert cli.main(["--file", str(catalog), "delete", "ui.label"]) == 0
    assert catalogs.load_catalog(catalog) == {"ui": {"other": "Other"}}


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
    data = catalogs.load_catalog(temp_catalog)
    assert catalogs.get_nested(data, "ui.common.btn_cancel") == "Cancel"
    assert catalogs.get_nested(data, "ui.preferences.title") == "Preferences"
    assert catalogs.get_nested(data, "ui.nonexistent") is None
    assert catalogs.get_nested(data, "ui.common.btn_cancel.sub") is None


def test_set_nested(temp_catalog: Path) -> None:
    data = catalogs.load_catalog(temp_catalog)
    catalogs.set_nested(data, "ui.offsite.title", "Offsite Mods")
    assert catalogs.get_nested(data, "ui.offsite.title") == "Offsite Mods"

    catalogs.set_nested(data, "ui.common.btn_cancel", "Abort")
    assert catalogs.get_nested(data, "ui.common.btn_cancel") == "Abort"


def test_delete_nested(temp_catalog: Path) -> None:
    data = catalogs.load_catalog(temp_catalog)
    assert catalogs.delete_nested(data, "ui.preferences.title") is True
    assert catalogs.get_nested(data, "ui.preferences.title") is None
    assert "preferences" not in data["ui"]
    assert catalogs.delete_nested(data, "ui.nonexistent") is False


def test_deep_merge(temp_catalog: Path) -> None:
    data = catalogs.load_catalog(temp_catalog)
    incoming = {
        "btn_delete": "Delete",
        "nested": {"key": "value"},
    }
    catalogs.deep_merge(data["ui"]["common"], incoming)
    assert catalogs.get_nested(data, "ui.common.btn_delete") == "Delete"
    assert catalogs.get_nested(data, "ui.common.btn_save") == "Save"
    assert catalogs.get_nested(data, "ui.common.nested.key") == "value"


def test_flatten_catalog(temp_catalog: Path) -> None:
    data = catalogs.load_catalog(temp_catalog)
    flattened = dict(catalogs.flatten_catalog(data))
    assert flattened["ui.common.btn_cancel"] == "Cancel"
    assert flattened["ui.preferences.title"] == "Preferences"
    assert isinstance(flattened["ui.common.items_count"], dict)


def test_atomic_save_and_reload(temp_catalog: Path) -> None:
    data = catalogs.load_catalog(temp_catalog)
    catalogs.set_nested(data, "ui.new_section.key", "value")
    catalogs.save_catalog_atomic(temp_catalog, data)

    reloaded = catalogs.load_catalog(temp_catalog)
    assert catalogs.get_nested(reloaded, "ui.new_section.key") == "value"


def test_cmd_search(temp_catalog: Path, capsys: pytest.CaptureFixture[str]) -> None:
    args = argparse.Namespace(
        file=str(temp_catalog),
        query="cancel",
        scope="all",
        limit=10,
    )
    code = catalog_commands.cmd_search(args)
    assert code == 0
    captured = capsys.readouterr()
    assert "ui.common.btn_cancel" in captured.out
    assert "Cancel" in captured.out


def test_cmd_validate(temp_catalog: Path, capsys: pytest.CaptureFixture[str]) -> None:
    args = argparse.Namespace(
        file=str(temp_catalog),
        check_code=False,
    )
    code = validation.cmd_validate(args)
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
    ret = audit.cmd_audit(args)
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

    assert cli.main(["--file", str(master), "status", "fr-FR", "--verbose"]) == 0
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

    assert cli.main(["--file", str(master), "status", "fr-FR"]) == 1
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
    monkeypatch.setattr(catalogs, "DEFAULT_CATALOG", master)
    plugin_master = tmp_path / "game_plugins" / "en-US.json"
    plugin_master.parent.mkdir()
    plugin_master.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(catalogs, "DEFAULT_PLUGIN_CATALOG", plugin_master)

    assert cli.main(["audit", "--strict", "--path", str(src)]) == int(key_error is not None)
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
    assert cli.main(args) == int(strict)
    output = capsys.readouterr()
    assert "scan incomplete (1 file checked, 1 error)" in output.err
    expected = f"{broken}:1:" if broken_kind == "syntax" else f"{broken}: error:"
    assert expected in output.err
    assert f"{valid}:1: warning" in output.err
    assert "Zero untranslated" not in output.out


def test_hardcoded_lint_reports_a_clean_valid_file(tmp_path, capsys):
    target = tmp_path / "view.py"
    target.write_text('widget.set_label(translate("ui.example"))\n')
    assert cli.main(["lint-hardcoded", "--path", str(target), "--strict"]) == 0
    assert "1 file checked" in capsys.readouterr().out


def test_catalog_syntax_diagnostic_includes_path_line_and_column(tmp_path, capsys):
    catalog = tmp_path / "catalog.json"
    catalog.write_text('{\n  "broken": ,\n}\n')
    assert cli.main(["--file", str(catalog), "validate"]) == 1
    assert f"{catalog}:2:13: error:" in capsys.readouterr().err


def test_inventory_scopes_and_shared_callers(split_catalog_source, capsys):
    _, _, src = split_catalog_source
    plugins = src / "configs/plugins"
    for directory in ("test_game", "other_game", "_workflows/test_flow", "generic"):
        root = plugins / directory
        (root / "translations").mkdir(parents=True)
        (root / "translations/en-US.json").write_text(json.dumps({"message": directory}))
        (root / "tools.yaml").write_text(
            "tools:\n  - name: Original.Name\n    description: i18n:local.message\n"
            "    config: {command_args: 'i18n:ignore', description: literal}\n"
        )
    (plugins / "test_game/troubleshoot_hooks.py").write_text('ctx.translate("shared.message")')
    (src / "cli").mkdir()
    (src / "cli/main.py").write_text('translate("ui.label")')
    command = ["inventory", "--path", str(src), "--json"]
    assert cli.main(command + ["--plugin", "test_game"]) == 0
    rows = json.loads(capsys.readouterr().out)
    assert {row["english"] for row in rows} == {
        "generic",
        "test_game",
        "What happened to {mod_name}?",
    }
    shared = next(row for row in rows if row["owner"] == "generic")
    assert {use["owner"] for use in shared["usage"]} == {"generic", "plugin:test_game"}
    assert any(
        use["file"].endswith("troubleshoot_hooks.py") and use["line"] == 1
        for use in shared["usage"]
    )
    assert cli.main(command + ["--workflow", "test_flow"]) == 0
    assert json.loads(capsys.readouterr().out)[0]["english"] == "_workflows/test_flow"
    assert cli.main(command + ["--owner", "app"]) == 0
    assert any(use["context"] == "cli" for use in json.loads(capsys.readouterr().out)[0]["usage"])
    audit = ["audit", "--strict", "--path", str(src)]
    assert cli.main(audit) == 0
    translations = plugins / "test_game/translations"
    (translations / "fr-FR.json").write_text("{}")
    assert cli.main(audit) == 0
    assert "missing (English fallback)" in capsys.readouterr().out
    (translations / "en-US.json").unlink()
    assert cli.main(audit) == 1
    assert "Catalog file not found" in capsys.readouterr().err


@pytest.mark.parametrize(
    "value", ['{"one":"Single"}', '{"other":"Many","invalid":"None"}', '{"other":2}']
)
def test_invalid_english_plural(tmp_path, value):
    catalog, src = catalog_source(tmp_path, {}, 'translate_plural("key", count=1)')
    catalog.write_text('{"key":' + value + "}")
    assert cli.main(["--file", str(catalog), "audit", "--strict", "--path", str(src)]) == 1


@pytest.mark.parametrize(
    ("translation", "error"),
    [
        ("<b>Text</b>", "PLACEHOLDERS"),
        ("<i>{mod_name}</i>", "MARKUP-MISMATCH"),
        ("<b>{mod_name}", "INVALID-MARKUP"),
        ("<b>{mod_name</b>", "INVALID-FORMAT"),
    ],
)
def test_locale_contract_without_python_kwargs(split_catalog_source, capsys, translation, error):
    _, master, src = split_catalog_source
    master.write_text('{"ui":{"question":"<b>{mod_name}</b>"}}')
    master.with_name("fr-FR.json").write_text(json.dumps({"ui": {"question": translation}}))
    assert cli.main(["audit", "--strict", "--path", str(src)]) == 1
    assert error in capsys.readouterr().err


@pytest.mark.parametrize(
    "field", ["title: Literal", "options: [{text: Literal}]", "actions: [{title: Literal}]"]
)
def test_bundled_prose_fails_both_validators(split_catalog_source, monkeypatch, capsys, field):
    import validate_plugin

    _, _, src = split_catalog_source
    plugins = src / "configs/plugins"
    monkeypatch.setattr(validate_plugin, "PLUGINS_DIR", plugins)
    path = plugins / "test_game/troubleshoot.yaml"
    path.write_text(f"steps:\n  start:\n    {field}\n    description: i18n:ui.question\n")
    assert any(
        "requires an i18n:" in msg for msg in validate_plugin.validate_troubleshoot_yaml(path)
    )
    assert cli.main(["audit", "--strict", "--path", str(src)]) == 1
    assert "requires an i18n:" in capsys.readouterr().err


def test_no_cross_owner_lookup_or_namespace_exemption(split_catalog_source, capsys):
    master, _, src = split_catalog_source
    master.write_text('{"ui":{"label":"Label","common":{"unused":"Unused"}}}')
    plugins = src / "configs/plugins"
    other = plugins / "other_game/translations"
    other.mkdir(parents=True)
    (other / "en-US.json").write_text('{"description":"Wrong owner"}')
    (plugins / "test_game/tools.yaml").write_text(
        "tools: [{name: Tool, description: 'i18n:local.description'}]"
    )
    assert cli.main(["audit", "--strict", "--path", str(src)]) == 1
    errors = capsys.readouterr().err
    assert "Missing translation key 'plugin:test_game::description'" in errors
    assert "✗ ui.common.unused" in errors
    assert "✗ plugin:other_game::description" in errors


def test_legacy_tool_name_is_checked_but_not_counted(split_catalog_source, capsys):
    _, master, src = split_catalog_source
    tools = src / "configs/plugins/test_game/tools.yaml"
    tools.write_text("tools: [{name: 'i18n:tools.name', description: 'i18n:ui.label'}]")
    command = ["inventory", "--json", "--path", str(src)]
    assert cli.main(command) == 1
    assert "requires a literal tool name" in capsys.readouterr().err
    master.write_text('{"tools":{"name":"Original"},"ui":{"question":"Question"}}')
    assert cli.main(["audit", "--strict", "--path", str(src)]) == 1
    assert "requires a literal tool name" in capsys.readouterr().err


def test_bundled_tool_description_policy_preserves_external_literals(
    split_catalog_source, monkeypatch
):
    import validate_plugin

    _, _, src = split_catalog_source
    plugins = src / "configs/plugins"
    monkeypatch.setattr(validate_plugin, "PLUGINS_DIR", plugins)
    tools = plugins / "test_game/tools.yaml"
    tools.write_text("tools: [{name: Original.Name, description: Literal}]")
    assert any(
        "description requires" in issue for issue in validate_plugin.validate_tools_yaml(tools)
    )
    external = src / "tools.yaml"
    external.write_text(tools.read_text())
    assert not any(
        "description requires" in issue for issue in validate_plugin.validate_tools_yaml(external)
    )


@pytest.mark.parametrize("index", [0, 1])
def test_column_inventory_uses_unpacked_property_not_display_id(tmp_path, capsys, index):
    values = ["active_version", "version"]
    if index:
        values.reverse()
    targets = ["prop", "other"] if not index else ["other", "prop"]
    catalog, src = catalog_source(
        tmp_path,
        {"columns": {"version_name": "Version", "active_version_name": "Version"}},
        f'win.columns = {{"version": {tuple(values)!r}}}\n'
        f"{', '.join(targets)} = win.columns[selected]\n"
        'translate(f"columns.{prop}_name")',
    )
    assert references.find_orphan_keys(src, catalog) == ["columns.version_name"]
    assert cli.main(["--file", str(catalog), "inventory", "--json", "--path", str(src)]) == 0
    rows = {row["key"]: row["usage"] for row in json.loads(capsys.readouterr().out)}
    assert not rows["columns.version_name"]
    assert [use["line"] for use in rows["columns.active_version_name"]] == [3]


def test_aliases_validation_and_metadata_exclusion(split_catalog_source, capsys):
    master, plugin_master, src = split_catalog_source
    plugin_master.unlink()
    plugins = src / "configs/plugins"
    game_dir = plugins / "test_game"
    (game_dir / "translations").mkdir(parents=True)
    (game_dir / "translations/en-US.json").write_text('{"hint": "Hint"}')
    (game_dir / "troubleshoot.yaml").write_text("steps:\n  start:\n    title: i18n:local.hint\n")
    aliases = master.parent / ".metadata" / "aliases.json"
    aliases.parent.mkdir(parents=True)
    aliases.write_text(
        json.dumps(
            {
                "ui.old.hint": {"owner": "plugin:test_game", "key": "hint"},
                "tools.presets.sample.name": {"literal": "Sample Tool"},
            }
        )
    )
    assert cli.main(["audit", "--strict", "--path", str(src)]) == 0

    aliases.write_text(
        json.dumps({"ui.old.broken": {"owner": "plugin:test_game", "key": "missing"}})
    )
    assert cli.main(["audit", "--strict", "--path", str(src)]) == 1
    assert "targets missing English key 'plugin:test_game::missing'" in capsys.readouterr().err

    aliases.write_text(json.dumps({"ui.label": {"literal": "Collision"}}))
    assert cli.main(["audit", "--strict", "--path", str(src)]) == 1
    assert "collides with an active catalog key" in capsys.readouterr().err


def test_audit_validates_localized_help_pages(split_catalog_source, capsys):
    _, plugin_master, src = split_catalog_source
    plugin_master.unlink()
    plugins = src / "configs/plugins"
    (plugins / "test_game/translations").mkdir(parents=True)
    (plugins / "test_game/translations/en-US.json").write_text('{"hint": "Hint"}')
    (plugins / "test_game/troubleshoot.yaml").write_text(
        "steps:\n  start:\n    title: i18n:local.hint\n"
    )
    wiki = src.parent / "docs" / "wiki"
    wiki.mkdir(parents=True)
    (wiki / "Home.md").write_text("# Home\n", encoding="utf-8")
    (wiki / "Guide.md").write_text("# Guide\n", encoding="utf-8")
    de_dir = wiki / "locales" / "de-DE"
    de_dir.mkdir(parents=True)
    (de_dir / "Home.md").write_text("# Startseite\n", encoding="utf-8")

    # Partial and outdated localized Help passes audit (Help coverage is optional)
    assert cli.main(["audit", "--strict", "--path", str(src)]) == 0
    assert "help/de-DE: 0 current, 1 outdated, 0 withdrawn, 1 missing" in capsys.readouterr().out

    # Broken link in localized Help fails audit
    (de_dir / "Home.md").write_text("# Startseite\n\n[Broken](MissingPage.md)\n", encoding="utf-8")
    assert cli.main(["audit", "--strict", "--path", str(src)]) == 1
    assert "broken link 'MissingPage.md'" in capsys.readouterr().err


def test_save_catalog_atomic_sets_readable_mode_and_preserves_existing_mode(tmp_path: Path) -> None:
    import stat

    new_file = tmp_path / "new-catalog.json"
    catalogs.save_catalog_atomic(new_file, {"ui": {"ok": "OK"}})
    assert stat.S_IMODE(new_file.stat().st_mode) == 0o644

    new_file.chmod(0o640)
    catalogs.save_catalog_atomic(new_file, {"ui": {"ok": "Updated"}})
    assert stat.S_IMODE(new_file.stat().st_mode) == 0o640


def test_flatten_catalog_recurses_into_namespaces_with_plural_category_keys() -> None:
    data = {
        "steps": {
            "one": {"title": "First"},
            "two": {"title": "Second"},
            "other": {"label": "Fallback"},
        },
        "files": {"one": "1 file", "other": "{count} files"},
        "invalid_plural": {"one": 123},
    }
    flattened = dict(catalogs.flatten_catalog(data))
    assert flattened == {
        "steps.one.title": "First",
        "steps.two.title": "Second",
        "steps.other.label": "Fallback",
        "files": {"one": "1 file", "other": "{count} files"},
        "invalid_plural": {"one": 123},
    }


def test_set_json_and_merge_reject_duplicate_json_keys(tmp_path: Path, capsys) -> None:
    catalog = tmp_path / "en-US.json"
    catalog.write_text('{"ui": {"ok": "OK"}}\n', encoding="utf-8")
    before = catalog.read_text(encoding="utf-8")

    assert (
        cli.main(
            [
                "--file",
                str(catalog),
                "set",
                "ui.items",
                '{"one": "A", "one": "B", "other": "C"}',
                "--json",
            ]
        )
        == 1
    )
    assert "Duplicate JSON property" in capsys.readouterr().err
    assert catalog.read_text(encoding="utf-8") == before

    assert cli.main(["--file", str(catalog), "merge", "ui", '{"dup": "1", "dup": "2"}']) == 1
    assert "Duplicate JSON property" in capsys.readouterr().err
    assert catalog.read_text(encoding="utf-8") == before
