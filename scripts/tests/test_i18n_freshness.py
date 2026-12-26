"""Tests for translation freshness tracking, fingerprinting, approval binding, and reporting."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import i18n  # noqa: E402
import i18n_freshness as freshness  # noqa: E402

from dunamodmanager.core.i18n.manager import I18nManager  # noqa: E402


@pytest.fixture
def multi_owner_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    """Create a multi-owner workspace with app, legacy, generic, workflow, and plugin catalogs."""
    translations = tmp_path / "translations"
    app_en = translations / "en-US.json"
    app_en.parent.mkdir(parents=True)
    app_en.write_text(
        json.dumps(
            {
                "ui": {
                    "save": "Save",
                    "items": {"one": "1 item", "other": "{count} items"},
                }
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    legacy_en = translations / "game_plugins" / "en-US.json"
    legacy_en.parent.mkdir(parents=True)
    legacy_en.write_text(
        json.dumps({"tools": {"legacy_name": "ToolName"}, "legacy": {"hint": "Legacy hint"}}),
        encoding="utf-8",
    )

    src = tmp_path / "source"
    src.mkdir()
    (src / "view.py").write_text(
        'translate("ui.save")\ntranslate_plural("ui.items", count=2)\n',
        encoding="utf-8",
    )

    plugins = src / "configs" / "plugins"
    generic_dir = plugins / "generic"
    (generic_dir / "translations").mkdir(parents=True)
    generic_en = generic_dir / "translations" / "en-US.json"
    generic_en.write_text(json.dumps({"shared_hint": "Shared hint"}), encoding="utf-8")
    (generic_dir / "tools.yaml").write_text(
        "tools:\n  - name: SharedTool\n    description: i18n:shared.shared_hint\n",
        encoding="utf-8",
    )

    workflow_dir = plugins / "_workflows" / "common_flow"
    (workflow_dir / "translations").mkdir(parents=True)
    workflow_en = workflow_dir / "translations" / "en-US.json"
    workflow_en.write_text(json.dumps({"step_title": "Check logs"}), encoding="utf-8")
    (workflow_dir / "troubleshoot.yaml").write_text(
        "steps:\n  start:\n    title: i18n:local.step_title\n",
        encoding="utf-8",
    )

    game_dir = plugins / "test_game"
    (game_dir / "translations").mkdir(parents=True)
    game_en = game_dir / "translations" / "en-US.json"
    game_en.write_text(
        json.dumps(
            {
                "desc": "Launch helper",
                "step": "Verify installation",
                "count": {"one": "1 file", "other": "{count} files"},
            }
        ),
        encoding="utf-8",
    )
    (game_dir / "tools.yaml").write_text(
        "tools:\n"
        "  - name: FirstTool\n"
        "    description: i18n:local.desc\n"
        "  - name: SecondTool\n"
        "    description: i18n:shared.shared_hint\n",
        encoding="utf-8",
    )
    (game_dir / "troubleshoot.yaml").write_text(
        "steps:\n  start:\n    title: i18n:local.step\n    description: i18n:legacy.hint\n",
        encoding="utf-8",
    )
    (game_dir / "troubleshoot_hooks.py").write_text(
        'ctx.translate_plural("local.count", count=1)\n',
        encoding="utf-8",
    )

    empty_game_dir = plugins / "empty_game"
    (empty_game_dir / "translations").mkdir(parents=True)
    empty_en = empty_game_dir / "translations" / "en-US.json"
    empty_en.write_text("{}", encoding="utf-8")

    monkeypatch.setattr(i18n, "DEFAULT_CATALOG", app_en)
    monkeypatch.setattr(i18n, "DEFAULT_PLUGIN_CATALOG", legacy_en)

    return {
        "src": src,
        "app_en": app_en,
        "legacy_en": legacy_en,
        "generic_en": generic_en,
        "workflow_en": workflow_en,
        "game_en": game_en,
        "empty_en": empty_en,
    }


def test_formatting_only_edits_do_not_invalidate_freshness(
    multi_owner_workspace: dict[str, Path],
) -> None:
    src = multi_owner_workspace["src"]
    app_en = multi_owner_workspace["app_en"]
    app_de = app_en.with_name("de-DE.json")
    app_de.write_text(
        json.dumps(
            {
                "ui": {
                    "save": "Speichern",
                    "items": {"one": "1 Eintrag", "other": "{count} Einträge"},
                }
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    en_entries = dict(i18n.flatten_catalog(i18n.load_catalog(app_en)))
    de_entries = dict(i18n.flatten_catalog(i18n.load_catalog(app_de)))
    records = {
        key: freshness.ReviewRecord.from_messages(en_entries[key], de_entries[key])
        for key in en_entries
    }
    freshness.save_review_metadata(
        freshness.metadata_path(app_en, "de-DE"),
        locale="de-DE",
        owner="app",
        records=records,
    )

    # Reformat both English and German JSON: minify, reorder keys, reorder plural forms.
    app_en.write_text(
        '{"ui":{"items":{"other":"{count} items","one":"1 item"},"save":"Save"}}',
        encoding="utf-8",
    )
    app_de.write_text(
        '{\n    "ui": {\n        "items": {"other": "{count} Einträge", "one": "1 Eintrag"},\n'
        '        "save": "Speichern"\n    }\n}\n',
        encoding="utf-8",
    )

    report = i18n.evaluate_locale_freshness(src, "de-DE", owner_filter="app")
    app_report = report.owner_report("app")
    assert app_report is not None
    assert app_report.current == 2
    assert app_report.outdated == 0
    assert app_report.freshness == 1.0

    # Formatting-only locale changes emit zero approvals in diff.
    reformatted_de = dict(i18n.flatten_catalog(i18n.load_catalog(app_de)))
    assert (
        freshness.approvals_from_translation_diff(
            "app",
            base_english=en_entries,
            base_locale=de_entries,
            submitted_locale=reformatted_de,
        )
        == []
    )


def test_plural_messages_are_tracked_as_a_single_message() -> None:
    en_v1 = {"one": "{count} mod", "other": "{count} mods"}
    tr_v1 = {"one": "{count} Mod", "other": "{count} Mods"}
    record = freshness.ReviewRecord.from_messages(en_v1, tr_v1)

    # Reordered plural keys remain current.
    reordered_en = {"other": "{count} mods", "one": "{count} mod"}
    reordered_tr = {"other": "{count} Mods", "one": "{count} Mod"}
    assert (
        freshness.classify_entry("app", "ui.mods", reordered_en, reordered_tr, record).state
        is freshness.FreshnessState.CURRENT
    )

    # Adding a plural form in English marks the single message outdated and retains snapshot.
    en_v2 = {"zero": "No mods", "one": "{count} mod", "other": "{count} mods"}
    changed = freshness.classify_entry("app", "ui.mods", en_v2, tr_v1, record)
    assert changed.state is freshness.FreshnessState.OUTDATED
    assert changed.reason == "english_changed"
    assert changed.reviewed_english == {"one": "{count} mod", "other": "{count} mods"}

    # Editing one plural form in translation without approval marks it outdated.
    tr_v2 = {"one": "{count} Modifikation", "other": "{count} Mods"}
    tr_changed = freshness.classify_entry("app", "ui.mods", en_v1, tr_v2, record)
    assert tr_changed.state is freshness.FreshnessState.OUTDATED
    assert tr_changed.reason == "translation_changed"


def test_changed_english_affects_only_changed_key_and_preserves_reviewed_baseline() -> None:
    base_en = {"a": "Save file", "b": "Cancel"}
    base_tr = {}
    submitted_tr = {"a": "Datei speichern", "b": "Abbrechen"}

    approvals = freshness.approvals_from_translation_diff(
        "app", base_english=base_en, base_locale=base_tr, submitted_locale=submitted_tr
    )

    # English for 'a' changed before reconciliation; 'b' stayed the same.
    main_en = {"a": "Save changes", "b": "Cancel"}
    records, outcomes = freshness.reconcile_approvals(
        "app",
        english_entries=main_en,
        locale_entries=submitted_tr,
        existing_records={},
        approvals=approvals,
    )
    by_key = {o.key: o.status for o in outcomes}
    assert by_key == {
        "a": freshness.ApprovalStatus.ENGLISH_CHANGED,
        "b": freshness.ApprovalStatus.ACCEPTED,
    }

    # 'b' is current; 'a' is preserved as outdated with the exact v1 reviewed snapshot.
    entry_a = freshness.classify_entry(
        "app", "a", main_en["a"], submitted_tr["a"], records.get("a")
    )
    entry_b = freshness.classify_entry(
        "app", "b", main_en["b"], submitted_tr["b"], records.get("b")
    )
    assert entry_a.state is freshness.FreshnessState.OUTDATED
    assert entry_a.reason == "english_changed"
    assert entry_a.reviewed_english == "Save file"
    assert entry_a.english == "Save changes"
    assert entry_b.state is freshness.FreshnessState.CURRENT


def test_concurrent_translation_edit_discards_stale_approval() -> None:
    english = {"title": "Settings"}
    approval = freshness.ReviewApproval.from_messages(
        "app", "title", english["title"], "Einstellungen"
    )

    # Concurrent edit changed the translation before the approval was applied.
    current_locale = {"title": "Optionen"}
    records, outcomes = freshness.reconcile_approvals(
        "app",
        english_entries=english,
        locale_entries=current_locale,
        existing_records={},
        approvals=[approval],
    )
    assert len(outcomes) == 1
    assert outcomes[0].status is freshness.ApprovalStatus.TRANSLATION_CHANGED
    assert "title" not in records
    classified = freshness.classify_entry(
        "app", "title", english["title"], current_locale["title"], records.get("title")
    )
    assert classified.state is freshness.FreshnessState.OUTDATED
    assert classified.reason == "no_review_record"


def test_removals_clear_review_records_and_classify_obsolete(tmp_path: Path) -> None:
    english = {"kept": "Keep", "deleted_tr": "Delete me"}
    initial_locale = {"kept": "Behalten", "deleted_tr": "Lösch mich"}
    initial_records = {
        k: freshness.ReviewRecord.from_messages(english[k], initial_locale[k]) for k in english
    }

    # Deleting a translation clears its review record and classifies it as missing.
    after_tr_delete = {"kept": "Behalten"}
    stale_approval = freshness.ReviewApproval.from_messages(
        "app", "deleted_tr", english["deleted_tr"], "Lösch mich"
    )
    updated_records, outcomes = freshness.reconcile_approvals(
        "app",
        english_entries=english,
        locale_entries=after_tr_delete,
        existing_records=initial_records,
        approvals=[stale_approval],
    )
    assert outcomes[0].status is freshness.ApprovalStatus.TRANSLATION_MISSING
    assert "deleted_tr" not in updated_records
    assert "kept" in updated_records

    report = freshness.evaluate_owner_freshness(
        "app",
        english_file=tmp_path / "en-US.json",
        locale_file=tmp_path / "de-DE.json",
        metadata_file=tmp_path / ".metadata" / "de-DE.json",
        english_entries=english,
        locale_entries=after_tr_delete,
        review_records=updated_records,
    )
    assert report.current == 1
    assert report.missing == 1
    assert report.outdated == 0
    assert report.obsolete == 0

    # Removing an English key classifies the leftover locale entry as obsolete and discards approvals.
    reduced_english = {"kept": "Keep"}
    obsolete_locale = {"kept": "Behalten", "retired": "Veraltet"}
    obsolete_approval = freshness.ReviewApproval.from_messages(
        "app", "retired", "Old English", "Veraltet"
    )
    _, obs_outcomes = freshness.reconcile_approvals(
        "app",
        english_entries=reduced_english,
        locale_entries=obsolete_locale,
        existing_records=updated_records,
        approvals=[obsolete_approval],
    )
    assert obs_outcomes[0].status is freshness.ApprovalStatus.ENGLISH_MISSING

    obs_report = freshness.evaluate_owner_freshness(
        "app",
        english_file=tmp_path / "en-US.json",
        locale_file=tmp_path / "de-DE.json",
        metadata_file=tmp_path / ".metadata" / "de-DE.json",
        english_entries=reduced_english,
        locale_entries=obsolete_locale,
        review_records=updated_records,
    )
    assert obs_report.english_total == 1
    assert obs_report.current == 1
    assert obs_report.obsolete == 1
    assert obs_report.coverage == 1.0
    assert obs_report.freshness == 1.0

    # Saving empty records removes the metadata file and empty .metadata directory.
    meta_file = freshness.metadata_path(tmp_path / "en-US.json", "de-DE")
    freshness.save_review_metadata(meta_file, locale="de-DE", owner="app", records=updated_records)
    assert meta_file.is_file()
    freshness.save_review_metadata(meta_file, locale="de-DE", owner="app", records={})
    assert not meta_file.exists()
    assert not meta_file.parent.exists()


def test_delayed_jobs_use_persisted_evidence_and_do_not_downgrade_current(tmp_path: Path) -> None:
    evidence_file = tmp_path / "review_evidence.json"
    en_v1 = {"a": "Open", "b": "Close"}
    tr_v1 = {"a": "Öffnen", "b": "Schließen"}

    # Job 1 persisted review evidence against v1.
    approvals_v1 = [
        freshness.ReviewApproval.from_messages("app", k, en_v1[k], tr_v1[k]) for k in sorted(en_v1)
    ]
    freshness.save_review_evidence(evidence_file, locale="de-DE", approvals=approvals_v1)

    # Before delayed Job 1 runs, English changes 'a' to v2 and a newer approval confirms 'a' for v2.
    en_v2 = {"a": "Open file", "b": "Close"}
    newer_approval = freshness.ReviewApproval.from_messages("app", "a", en_v2["a"], tr_v1["a"])
    records_after_newer, outcomes_newer = freshness.reconcile_approvals(
        "app",
        english_entries=en_v2,
        locale_entries=tr_v1,
        existing_records={},
        approvals=[newer_approval],
    )
    assert outcomes_newer[0].status is freshness.ApprovalStatus.ACCEPTED

    records_after_third, _ = freshness.reconcile_approvals(
        "app",
        english_entries={"a": "Open document", "b": "Close"},
        locale_entries=tr_v1,
        existing_records=records_after_newer,
        approvals=approvals_v1,
    )
    assert records_after_third["a"].reviewed_english == "Open file"

    # Now delayed Job 1 runs from persisted evidence.
    loaded_locale, loaded_approvals = freshness.load_review_evidence(evidence_file)
    assert loaded_locale == "de-DE"
    records_after_delayed, outcomes_delayed = freshness.reconcile_approvals(
        "app",
        english_entries=en_v2,
        locale_entries=tr_v1,
        existing_records=records_after_newer,
        approvals=loaded_approvals,
    )
    status_by_key = {o.key: o.status for o in outcomes_delayed}
    # 'a' is NOT downgraded by the older delayed job; 'b' is accepted.
    assert status_by_key == {
        "a": freshness.ApprovalStatus.STALE_SUPERSEDED,
        "b": freshness.ApprovalStatus.ACCEPTED,
    }
    assert records_after_delayed["a"].reviewed_english == "Open file"
    assert (
        freshness.classify_entry(
            "app", "a", en_v2["a"], tr_v1["a"], records_after_delayed["a"]
        ).state
        is freshness.FreshnessState.CURRENT
    )
    assert (
        freshness.classify_entry(
            "app", "b", en_v2["b"], tr_v1["b"], records_after_delayed["b"]
        ).state
        is freshness.FreshnessState.CURRENT
    )


def test_squash_merge_cannot_silently_advance_reviewed_english(tmp_path: Path) -> None:
    # Contributor branched from English v1 and translated both keys.
    pr_base_english = {"title": "Deploy", "subtitle": "Apply staged files"}
    pr_base_locale: dict[str, str] = {}
    pr_submitted_locale = {"title": "Bereitstellen", "subtitle": "Dateien anwenden"}

    evidence_path = tmp_path / "pr_evidence.json"
    pr_approvals = freshness.approvals_from_translation_diff(
        "app",
        base_english=pr_base_english,
        base_locale=pr_base_locale,
        submitted_locale=pr_submitted_locale,
    )
    freshness.save_review_evidence(evidence_path, locale="de-DE", approvals=pr_approvals)

    # Meanwhile main updated 'subtitle' to v2; PR is squash-merged so main's parent already has v2.
    main_after_squash_english = {"title": "Deploy", "subtitle": "Deploy staged mods to game"}

    _, loaded_approvals = freshness.load_review_evidence(evidence_path)
    records, outcomes = freshness.reconcile_approvals(
        "app",
        english_entries=main_after_squash_english,
        locale_entries=pr_submitted_locale,
        existing_records={},
        approvals=loaded_approvals,
    )
    by_key = {o.key: o.status for o in outcomes}
    assert by_key == {
        "subtitle": freshness.ApprovalStatus.ENGLISH_CHANGED,
        "title": freshness.ApprovalStatus.ACCEPTED,
    }

    report = freshness.evaluate_owner_freshness(
        "app",
        english_file=tmp_path / "en-US.json",
        locale_file=tmp_path / "de-DE.json",
        metadata_file=tmp_path / ".metadata" / "de-DE.json",
        english_entries=main_after_squash_english,
        locale_entries=pr_submitted_locale,
        review_records=records,
    )
    assert report.current == 1
    assert report.outdated == 1
    subtitle_entry = next(e for e in report.entries if e.key == "subtitle")
    assert subtitle_entry.reviewed_english == "Apply staged files"
    assert subtitle_entry.english == "Deploy staged mods to game"

    # A squash merge with NO persisted evidence leaves all translations outdated (never auto-current).
    unverified_report = freshness.evaluate_owner_freshness(
        "app",
        english_file=tmp_path / "en-US.json",
        locale_file=tmp_path / "de-DE.json",
        metadata_file=tmp_path / ".metadata" / "de-DE.json",
        english_entries=main_after_squash_english,
        locale_entries=pr_submitted_locale,
        review_records={},
    )
    assert unverified_report.current == 0
    assert unverified_report.outdated == 2


def test_unknown_review_history_and_ambiguous_evidence_are_conservative(
    multi_owner_workspace: dict[str, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    src = multi_owner_workspace["src"]
    app_en = multi_owner_workspace["app_en"]
    app_de = app_en.with_name("de-DE.json")
    # Complete translation with identical valid text ("Save") and translated plural, but NO metadata.
    app_de.write_text(
        json.dumps(
            {
                "ui": {
                    "save": "Save",
                    "items": {"one": "1 Eintrag", "other": "{count} Einträge"},
                }
            }
        ),
        encoding="utf-8",
    )

    # Bootstrap never marks existing translations current.
    report = i18n.evaluate_locale_freshness(src, "de-DE", owner_filter="app")
    app_report = report.owner_report("app")
    assert app_report is not None
    assert app_report.coverage == 1.0
    assert app_report.freshness == 0.0
    assert app_report.outdated == 2
    assert all(e.reason == "no_review_record" for e in app_report.entries)

    # Explicit approval allows identical source and translated text ("Save" -> "Save") to be current.
    approval_ok = freshness.ReviewApproval.from_messages("app", "ui.save", "Save", "Save")
    en_flat = dict(i18n.flatten_catalog(i18n.load_catalog(app_en)))
    de_flat = dict(i18n.flatten_catalog(i18n.load_catalog(app_de)))
    records, outcomes = freshness.reconcile_approvals(
        "app",
        english_entries=en_flat,
        locale_entries=de_flat,
        existing_records={},
        approvals=[approval_ok],
    )
    assert outcomes[0].status is freshness.ApprovalStatus.ACCEPTED
    assert (
        freshness.classify_entry(
            "app", "ui.save", en_flat["ui.save"], de_flat["ui.save"], records["ui.save"]
        ).state
        is freshness.FreshnessState.CURRENT
    )

    # Conflicting approvals for the same key are rejected as ambiguous.
    conflict_a = freshness.ReviewApproval.from_messages("app", "ui.save", "Save", "Save")
    conflict_b = freshness.ReviewApproval.from_messages("app", "ui.save", "Save now", "Save")
    _, conflict_outcomes = freshness.reconcile_approvals(
        "app",
        english_entries=en_flat,
        locale_entries=de_flat,
        existing_records={},
        approvals=[conflict_a, conflict_b],
    )
    assert conflict_outcomes[0].status is freshness.ApprovalStatus.AMBIGUOUS

    # Corrupt review metadata is treated conservatively in status and fails strict audit.
    meta_file = freshness.metadata_path(app_en, "de-DE")
    meta_file.parent.mkdir(parents=True, exist_ok=True)
    meta_file.write_text(
        json.dumps(
            {
                "version": 1,
                "locale": "de-DE",
                "owner": "app",
                "entries": {
                    "ui.save": {
                        "reviewed_english": "Save",
                        "source_fingerprint": "sha256:" + ("0" * 64),
                        "translation_fingerprint": freshness.message_fingerprint("Save"),
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    corrupt_report = i18n.evaluate_locale_freshness(src, "de-DE", owner_filter="app")
    corrupt_owner = corrupt_report.owner_report("app")
    assert corrupt_owner is not None
    assert corrupt_owner.metadata_error is not None
    assert corrupt_owner.current == 0
    assert corrupt_owner.outdated == 2
    assert all(e.reason == "invalid_review_record" for e in corrupt_owner.entries)

    assert i18n.main(["audit", "--strict", "--path", str(src)]) == 1
    assert "does not match reviewed_english snapshot" in capsys.readouterr().err


def test_per_owner_coverage_freshness_excludes_invariants_obsolete_and_duplicates(
    multi_owner_workspace: dict[str, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    src = multi_owner_workspace["src"]
    game_en = multi_owner_workspace["game_en"]
    game_de = game_en.with_name("de-DE.json")
    # Partial locale: ONLY plugin:test_game has a de-DE catalog (plus an obsolete key).
    game_de.write_text(
        json.dumps(
            {
                "desc": "Hilfsprogramm starten",
                "step": "Installation prüfen",
                "retired_key": "Alt",
            }
        ),
        encoding="utf-8",
    )
    # Approve only 'desc'; leave 'step' unreviewed (outdated) and 'count' absent (missing).
    freshness.save_review_metadata(
        freshness.metadata_path(game_en, "de-DE"),
        locale="de-DE",
        owner="plugin:test_game",
        records={
            "desc": freshness.ReviewRecord.from_messages("Launch helper", "Hilfsprogramm starten")
        },
    )

    assert i18n.main(["status", "de-DE", "--path", str(src), "--json", "--verbose"]) == 0
    payload = json.loads(capsys.readouterr().out)
    owners = {row["owner"]: row for row in payload["owners"]}

    # Separate per-owner totals:
    # - plugin:test_game owns 3 keys (desc, step, count); shared_hint and legacy.hint are NOT duplicated here.
    game = owners["plugin:test_game"]
    assert game["english_total"] == 3
    assert game["present"] == 2
    assert game["current"] == 1
    assert game["outdated"] == 1
    assert game["missing"] == 1
    assert game["obsolete"] == 1
    assert game["coverage_display"] == "66.7%"
    assert game["freshness_display"] == "33.3%"

    # - legacy owns 2 keys in JSON, but tools.legacy_name is invariant-only -> excluded (english_total == 1).
    legacy_report = freshness.evaluate_owner_freshness(
        "legacy",
        english_file=multi_owner_workspace["legacy_en"],
        locale_file=multi_owner_workspace["legacy_en"].with_name("de-DE.json"),
        metadata_file=freshness.metadata_path(multi_owner_workspace["legacy_en"], "de-DE"),
        english_entries={"tools.legacy_name": "ToolName", "legacy.hint": "Legacy hint"},
        locale_entries={},
        review_records={},
        invariant_keys={"tools.legacy_name"},
    )
    assert legacy_report.english_total == 1
    assert legacy_report.missing == 1
    legacy = owners["legacy"]
    assert legacy["english_total"] == 2
    assert legacy["missing"] == 2
    assert legacy["coverage_display"] == "0.0%"
    assert legacy["freshness_display"] == "0.0%"

    # - generic owns 1 key (shared_hint), workflow:common_flow owns 1 key (step_title), app owns 2 keys.
    assert owners["generic"]["english_total"] == 1
    assert owners["workflow:common_flow"]["english_total"] == 1
    assert owners["app"]["english_total"] == 2

    # - empty_game has 0 translatable entries -> N/A for both coverage and freshness.
    empty = owners["plugin:empty_game"]
    assert empty["english_total"] == 0
    assert empty["coverage"] is None
    assert empty["freshness"] is None
    assert empty["coverage_display"] == "N/A"
    assert empty["freshness_display"] == "N/A"

    # Partial locale files were NOT created for other owners.
    assert not multi_owner_workspace["app_en"].with_name("de-DE.json").exists()
    assert not multi_owner_workspace["generic_en"].with_name("de-DE.json").exists()

    # Owner filtering via --plugin works in human-readable mode.
    assert i18n.main(["status", "de-DE", "--path", str(src), "--plugin", "test_game", "-v"]) == 0
    text_out = capsys.readouterr().out
    assert "Owner plugin:test_game: coverage=66.7% (2/3), freshness=33.3% (1/3)" in text_out
    assert "Outdated keys:" in text_out
    assert "- step (no_review_record)" in text_out
    assert "Missing keys:" in text_out
    assert "- count" in text_out
    assert "Obsolete keys:" in text_out
    assert "- retired_key" in text_out


def test_review_metadata_stays_outside_runtime_discovery_and_rejects_traversal(
    multi_owner_workspace: dict[str, Path],
) -> None:
    app_en = multi_owner_workspace["app_en"]
    meta_file = freshness.metadata_path(app_en, "fr-FR")
    freshness.save_review_metadata(
        meta_file,
        locale="fr-FR",
        owner="app",
        records={"ui.save": freshness.ReviewRecord.from_messages("Save", "Enregistrer")},
    )

    # Runtime I18nManager does not discover .metadata/fr-FR.json as an available locale.
    manager = I18nManager(translations_dir=app_en.parent)
    assert manager.get_available_locales() == ["en-US"]
    # CLI locale discovery also ignores .metadata/.
    assert i18n.discover_locales((app_en,)) == []

    # Path traversal and overly short/numeric locale codes are rejected.
    for bad_locale in ("../en-US", "de/DE", ".hidden", "", "..", "1", "a"):
        with pytest.raises(ValueError):
            freshness.metadata_path(app_en, bad_locale)


def test_write_json_atomic_sets_readable_mode(tmp_path: Path) -> None:
    import stat

    meta_file = tmp_path / ".metadata" / "de-DE.json"
    freshness.save_review_metadata(
        meta_file,
        locale="de-DE",
        owner="app",
        records={"ui.save": freshness.ReviewRecord.from_messages("Save", "Speichern")},
    )
    assert stat.S_IMODE(meta_file.stat().st_mode) == 0o644


def test_metadata_directory_symlink_is_rejected(tmp_path):
    folder = tmp_path / "translations"
    folder.mkdir()
    (folder / ".metadata").symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(ValueError, match="escapes"):
        freshness.metadata_path(folder / "en-US.json", "de-DE")
